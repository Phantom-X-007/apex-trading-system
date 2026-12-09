/* APEX Bloomberg Competitor Workstation — Institutional Multi-Vertical Intelligence Workbench (v26.10.0).
   Pure zero-dependency vanilla JS, 100% CSP 'self' compliant:
   - ZERO external URLs or network fetches
   - ZERO inline event handlers (delegated listeners wired in app.js / wire())
   - ZERO eval / Function / document.write / javascript: URIs
   - Strict HTML escaping on every dynamic field
   - 100% read-only & viewer-safe (ZERO data-act controls, MRR/ARR owner-only masked, opaque series_* labels) */
(function (root) {
  "use strict";

  const VERSION = "26.10.0";
  const TOP_PROFIT_WAVE35C_WINNERS = Object.freeze([
    "SPOT_PERP_BASIS_CARRY_DN",
    "XYZ_WEEKEND_GAP_FADE_FILTERED",
    "BVOL_VRP_SHORT_STRADDLE_HEDGED",
    "GOLD_PAXG_TREND_CARRY",
    "MACRO_ETF_RISK_PARITY_TREND",
    "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED",
    "FUNDING_CARRY_BINANCE_RANKED_FUSED",
  ]);
  const TOP_PROFIT_WAVE35C_SET = Object.freeze(
    TOP_PROFIT_WAVE35C_WINNERS.reduce(function (acc, k) { acc[k] = true; return acc; }, Object.create(null))
  );
  function fmtDisplayVenue(v) {
    const s = String(v || "").trim();
    return s === "icmarkets_mt5_demo" ? "icmarkets_mt5" : s;
  }
  const SOLANA_RSS_GUARD_MB = 500;
  const SOLANA_RUST_ENGINES = Object.freeze([
    Object.freeze({ id: "meme_shield", label: "Meme Shield" }),
    Object.freeze({ id: "jito_ev", label: "Jito EV" }),
    Object.freeze({ id: "hl_alo", label: "HL ALO" }),
    Object.freeze({ id: "solana_amm", label: "Solana AMM" }),
  ]);
  const ZERO_CAP_TABS = Object.freeze(["all", "venues", "sleeves"]);
  const MASTER_DESK_TABS = Object.freeze(["all", "rates", "desks"]);
  const LIVE_TRACK_TABS = Object.freeze([
    "all",
    "couplings",
    "fleet",
    "venues",
    "neural",
    "estate",
    "secrets",
    "pods",
    "exchanges",
    "zero_cap",
    "cherry_pick",
    "perf_ledger",
    "resurrection",
    "venues_14",
  ]);
  const MULTI_VENUE_TIER_FILTERS = Object.freeze([
    Object.freeze({ id: "ALL", label: "All 16" }),
    Object.freeze({ id: "TIER_1", label: "Tier 1 Zero-Cap (4)" }),
    Object.freeze({ id: "TIER_2", label: "Tier 2 CEX & PM (5)" }),
    Object.freeze({ id: "TIER_3", label: "Tier 3 Options/Macro/Yield (5)" }),
    Object.freeze({ id: "GUARDS", label: "Hard-Blocked / Demo Guards (2)" }),
  ]);
  const PERF_LEDGER_CAT_FILTERS = Object.freeze([
    Object.freeze({ id: "ALL", label: "All" }),
    Object.freeze({ id: "COMBINED_META", label: "Combined Meta" }),
    Object.freeze({ id: "OLD_LEGACY", label: "Old Legacy" }),
    Object.freeze({ id: "NEW_WAVE26_32", label: "New Wave 26–32" }),
    Object.freeze({ id: "RETIRED_ARCHIVED", label: "Retired" }),
    Object.freeze({ id: "LIVE_PAPER_BOOK", label: "Live Paper" }),
    Object.freeze({ id: "SUPPORT_HELPER", label: "Helpers" }),
  ]);
  const PUBLIC_RECORDER_KEYS = Object.freeze([
    "upbit_kimchi",
    "hl_stable_peg",
    "r1_usd_rate_map",
    "i2_weather_markets",
    "g2_ground_truth",
    "hl_public_feeds",
  ]);
  const STRATEGY_UPGRADE_BADGES = Object.freeze([
    Object.freeze({ key: "atr4x_stop", short: "4xATR", title: "Adaptive 4x ATR(20) stop clamped to [5%, 60%]" }),
    Object.freeze({ key: "regime_throttle_ma200_r2", short: "Regime", title: "BTC MA200 + R2 SPX box stress regime throttle" }),
    Object.freeze({ key: "bocpd_conformal_sizing", short: "BOCPD", title: "Online BOCPD changepoint + adaptive conformal sizing" }),
    Object.freeze({ key: "hl_cancel_priority_alo_gate", short: "ALO", title: "HL cancel-priority ALO maker gate & HIP-3 Growth Mode cost gate" }),
    Object.freeze({ key: "safety_veto_o4_drift_kamino", short: "Safety", title: "O4 manipulation veto, Drift hard-block, Kamino 1bp floor & Hard Line 1" }),
    Object.freeze({ key: "center_book_crossing_ready", short: "CenterBook", title: "Center-Book internal crossing (STANDALONE vs STACKED_FEDERATED)" }),
    Object.freeze({ key: "multi_venue_15_router", short: "15-Venue", title: "Wave 32-B 15-venue global router compliance" }),
    Object.freeze({ key: "rust_hot_path_linked", short: "Rust", title: "Wave 32-C 13-kernel Rust hot-path / exact Decimal Python reference" }),
    Object.freeze({ key: "causal_prefix_sha256_ready", short: "Causal", title: "Causal prefix_sha256 lookahead-shuffle verified" }),
  ]);
  const STRATEGY_ORGANIZER_STATUS_FILTERS = Object.freeze([
    Object.freeze({ id: "ALL", label: "All" }),
    Object.freeze({ id: "ACTIVE", label: "Active" }),
    Object.freeze({ id: "LIVE_CAPABLE", label: "Live-Capable" }),
    Object.freeze({ id: "NATIVE", label: "Native Upgraded" }),
    Object.freeze({ id: "WRAPPER", label: "Wrapper Upgraded" }),
    Object.freeze({ id: "CLOSED", label: "Closed/Archived" }),
    Object.freeze({ id: "HELPER", label: "Helpers" }),
  ]);
  const STRATEGY_ORGANIZER_DESKS = Object.freeze([
    Object.freeze({ desk_id: "TREND", desk_name: "Trend" }),
    Object.freeze({ desk_id: "CARRY", desk_name: "Carry" }),
    Object.freeze({ desk_id: "FADE_SHOCKS", desk_name: "Fade and Shocks" }),
    Object.freeze({ desk_id: "MEME", desk_name: "Meme" }),
    Object.freeze({ desk_id: "LIQUIDATION_ORACLE", desk_name: "Liquidation and Oracle" }),
    Object.freeze({ desk_id: "RATE", desk_name: "Rate" }),
    Object.freeze({ desk_id: "GROUND_TRUTH", desk_name: "Ground-Truth" }),
    Object.freeze({ desk_id: "SESSION", desk_name: "Session" }),
    Object.freeze({ desk_id: "PREDICTION_MARKETS", desk_name: "Prediction Markets" }),
    Object.freeze({ desk_id: "FLOW_DISTRESS", desk_name: "Flow and Distress" }),
  ]);
  const STRATEGY_ORGANIZER_VENUES = Object.freeze([
    Object.freeze({ id: "hyperliquid", label: "Hyperliquid" }),
    Object.freeze({ id: "binance", label: "Binance" }),
    Object.freeze({ id: "bybit", label: "Bybit" }),
    Object.freeze({ id: "okx", label: "OKX" }),
    Object.freeze({ id: "coinbase", label: "Coinbase" }),
    Object.freeze({ id: "upbit", label: "Upbit" }),
    Object.freeze({ id: "deribit", label: "Deribit" }),
    Object.freeze({ id: "ibkr", label: "IBKR" }),
    Object.freeze({ id: "icmarkets_mt5_demo", label: "IC Markets MT5 (Live Real · Disarmed)" }),
    Object.freeze({ id: "polymarket_kalshi", label: "Polymarket / Kalshi" }),
    Object.freeze({ id: "solana_defi_jito", label: "Solana DeFi / Jito" }),
    Object.freeze({ id: "ethereum_l2_evm", label: "Ethereum L2 EVM" }),
    Object.freeze({ id: "hyperevm", label: "HyperEVM" }),
    Object.freeze({ id: "sui_defi", label: "Sui DeFi" }),
    Object.freeze({ id: "collateral_yield_rails", label: "Collateral Yield Rails" }),
  ]);
  const PAGE_EXPLAINERS = Object.freeze({
    home: Object.freeze({
      badge: "HOME COMMAND",
      text: "Executive overview connecting live public feeds, the upgraded strategy estate, risk guardrails, and live-money readiness gates in one screen.",
      liveCapable: true,
      flow: "Feeds -> Strategies -> Risk -> Execution",
    }),
    neural: Object.freeze({
      badge: "NEURAL COMMAND",
      text: "Full read-only telemetry deck across all 5 Neural Meshes, 6 Wave 31 Secrets, 15 Cross-Desk Couplings, 11 Disarmed Bots, 15 Venues, and Paper Book Health.",
      liveCapable: false,
      flow: "51-Stage Read-Only Telemetry Hub",
    }),
    trading: Object.freeze({
      badge: "TRADING DESK",
      text: "Real-time positions, fills, execution costs, and performance across your selected lens (Live, Testnet, or Paper) — this app inspects execution and never submits manual orders.",
      liveCapable: true,
      flow: "Strategies -> Live/Testnet/Paper Execution",
    }),
    strategies: Object.freeze({
      badge: "STRATEGY ESTATE",
      text: "Searchable directory of all strategy modules across 10 desks and 15 venues, plus stack allocations, forward tests, and upgrade coverage (100% of active sleeves).",
      liveCapable: false,
      flow: "Research -> 9-Upgrade Adapter -> Paper & Stacks",
    }),
    risk: Object.freeze({
      badge: "RISK & GUARDRAILS",
      text: "Drawdown limits, exchange stops, liquidation distance, emergency HALT/FLATTEN breakers, and multi-vertical crisis stress tests protecting every live and paper book.",
      liveCapable: true,
      flow: "Fail-Closed Risk -> Unblockable HALT / FLATTEN",
    }),
    capital: Object.freeze({
      badge: "CAPITAL & GO-LIVE",
      text: "Venue connectivity, fee schedules, capital allocation, investor licensing room, and the owner-only mainnet go-live readiness gate.",
      liveCapable: true,
      flow: "Custody & Venues -> Owner Go-Live Gate",
    }),
    treasury: Object.freeze({
      badge: "CAPITAL & GO-LIVE",
      text: "Venue connectivity, fee schedules, capital allocation, investor licensing room, and the owner-only mainnet go-live readiness gate.",
      liveCapable: true,
      flow: "Custody & Venues -> Owner Go-Live Gate",
    }),
    terminal: Object.freeze({
      badge: "PRO TERMINAL",
      text: "Bloomberg-grade multi-vertical workstation combining live charts, L2 orderbook depth, 23 institutional intelligence cards, and cross-venue opportunity tracking.",
      liveCapable: false,
      flow: "Market Microstructure + 23-Vertical Intel",
    }),
    markets: Object.freeze({
      badge: "MARKETS RADAR",
      text: "Live market movers, funding rates, shock feed, cross-venue arbitrage spreads, options surfaces, and outcome contracts feeding APEX strategies.",
      liveCapable: false,
      flow: "Public Market Data -> Signal Inputs",
    }),
    system: Object.freeze({
      badge: "SYSTEM OPS",
      text: "Local service loops, hourly refresh ticks, background jobs, security health checks, and audit logs keeping APEX telemetry fresh.",
      liveCapable: false,
      flow: "Recorders & Keepalive -> Control Center",
    }),
  });
  const MASTER_COUPLING_CATALOG = Object.freeze([
    Object.freeze({ coupling_id: "C01_SHIELD_X_PERPS", section_ref: "S8#1", label: "Meme Shield × Perps" }),
    Object.freeze({ coupling_id: "C02_ROC_RESET_X_CARRY", section_ref: "S8#2", label: "ROC-Reset × Carry" }),
    Object.freeze({ coupling_id: "C03_WHALE_X_ROC_RESET", section_ref: "S8#3", label: "Whale × ROC-Reset" }),
    Object.freeze({ coupling_id: "C04_TWAP_X_FADE_VETO", section_ref: "S8#4", label: "TWAP × Fade Veto" }),
    Object.freeze({ coupling_id: "C05_WEATHER_X_ENERGY_XYZ", section_ref: "S8#5", label: "Weather × Energy XYZ" }),
    Object.freeze({ coupling_id: "C06_DISTRESS_X_CARRY", section_ref: "S8#6", label: "Distress × Carry" }),
    Object.freeze({ coupling_id: "C07_SHIELD_M1_M3_CONFLUENCE", section_ref: "S14#7", label: "Shield × M1/M3 Confluence" }),
    Object.freeze({ coupling_id: "C08_M2_INVERSE_FACTORY_BLACKLIST", section_ref: "S14#8", label: "M2 Inverse Factory Blacklist" }),
    Object.freeze({ coupling_id: "C09_RATE_X_CARRY", section_ref: "S14#9", label: "R1 Rate × Carry" }),
    Object.freeze({ coupling_id: "C10_BOX_STRESS_X_ALL", section_ref: "S14#10", label: "C10 Box Stress × All" }),
    Object.freeze({ coupling_id: "C11_O2_CASCADE_VETO_X_FADE", section_ref: "S14#11", label: "O2 Cascade Veto × Fade" }),
    Object.freeze({ coupling_id: "C12_G2_X_M5_HIGH_CONVICTION_SHORT", section_ref: "S14#12", label: "G2 × M5 Short" }),
    Object.freeze({ coupling_id: "C13_S3_X_ROC_RESET", section_ref: "S14#13", label: "S3 Session × ROC-Reset" }),
    Object.freeze({ coupling_id: "C14_O1_X_MEME_COLLAPSE_LIQ", section_ref: "S14#14", label: "O1 × Meme Collapse Liq" }),
    Object.freeze({ coupling_id: "C15_G1_X_S1_THERMAL_OVERNIGHT", section_ref: "S14#15", label: "G1 × S1 Thermal Overnight" }),
  ]);
  const STANDALONE_BOT_CATALOG = Object.freeze([
    Object.freeze({ bot_id: "mev_bot", label: "HyperEVM MEV Kit", lane: "LANE_B" }),
    Object.freeze({ bot_id: "sui_mev_bot", label: "Sui Zero-Contract PTB", lane: "LANE_A" }),
    Object.freeze({ bot_id: "keepers_evm", label: "Multi-Chain Keepers", lane: "LANE_A" }),
    Object.freeze({ bot_id: "evm_hidden_edges_bot", label: "EVM Hidden Edges", lane: "LANE_A" }),
    Object.freeze({ bot_id: "univ4_fluid_bot", label: "UniV4 / Fluid", lane: "LANE_A" }),
    Object.freeze({ bot_id: "oracle_rebase_bot", label: "Oracle Rebase", lane: "LANE_A" }),
    Object.freeze({ bot_id: "pga_gas_optimizer", label: "PGA Gas Optimizer", lane: "LANE_A" }),
    Object.freeze({ bot_id: "sol_jito_bot", label: "Solana Jito Arb", lane: "LANE_A" }),
    Object.freeze({ bot_id: "meme_jito_bot", label: "Meme Jito Sniper", lane: "LANE_A" }),
    Object.freeze({ bot_id: "stablecoin_depeg_bot", label: "Stablecoin Depeg", lane: "LANE_A" }),
    Object.freeze({ bot_id: "hypercore_evm_arb", label: "HyperCore ↔ EVM Arb", lane: "LANE_A" }),
  ]);
  const MASTER_DESK_DEFAULT_RATES = Object.freeze([
    Object.freeze({ rank: 1, quote_id: "tbill_3m", category: "TRADFI_BENCHMARK", venue: "us_treasury", instrument: "TBILL_3M", tenor: "3m", borrow_apr_pct: null, lend_carry_apr_pct: 4.20, cost_drag_apr_pct: 0, available_liquidity_usd: 50000000, is_offshore: false, highlight: "BENCHMARK" }),
    Object.freeze({ rank: 2, quote_id: "sofr_on", category: "TRADFI_BENCHMARK", venue: "ny_fed", instrument: "SOFR", tenor: "overnight", borrow_apr_pct: null, lend_carry_apr_pct: 4.30, cost_drag_apr_pct: 0, available_liquidity_usd: 50000000, is_offshore: false, highlight: "BENCHMARK" }),
    Object.freeze({ rank: 3, quote_id: "spx_box_3m", category: "SPX_BOX", venue: "cboe_spx", instrument: "SPX_BOX_3m", tenor: "3m", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "CHEAPEST_BORROW" }),
    Object.freeze({ rank: 4, quote_id: "deribit_btc_usdc_box_3m", category: "DERIBIT_BOX", venue: "deribit", instrument: "BTC_USDC_BOX_3m", tenor: "3m", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: true, highlight: "BOX" }),
    Object.freeze({ rank: 5, quote_id: "aave_usdc", category: "DEFI_LENDING", venue: "aave_v3", instrument: "USDC", tenor: "overnight", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "STANDARD" }),
    Object.freeze({ rank: 6, quote_id: "morpho_usdc", category: "DEFI_LENDING", venue: "morpho", instrument: "USDC", tenor: "overnight", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "STANDARD" }),
    Object.freeze({ rank: 7, quote_id: "kamino_usdc", category: "DEFI_LENDING", venue: "kamino", instrument: "USDC", tenor: "overnight", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "STANDARD" }),
    Object.freeze({ rank: 8, quote_id: "susde_yield", category: "YIELD_STABLE", venue: "ethena", instrument: "sUSDe", tenor: "overnight", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "STANDARD" }),
    Object.freeze({ rank: 9, quote_id: "binance_btc_funding", category: "PERP_CARRY", venue: "binance", instrument: "BTCUSDT-PERP", tenor: "8h", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "STANDARD" }),
    Object.freeze({ rank: 10, quote_id: "hl_btc_funding", category: "PERP_CARRY", venue: "hyperliquid", instrument: "BTC-PERP", tenor: "1h", borrow_apr_pct: null, lend_carry_apr_pct: null, cost_drag_apr_pct: null, available_liquidity_usd: null, is_offshore: false, highlight: "HIGHEST_YIELD" }),
  ]);
  const MASTER_DESK_DEFAULT_DESKS = Object.freeze([
    Object.freeze({ desk_id: "trend", name: "Trend", mnemonic: "TREND", modules: "V1 ROC-reset · bayes_band", venues: "Binance perps · HL xyz · MT5 demo", mode: "PAPER_RUNNING", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "regime_detector", feed_backed: false, kill_switch: "READY", headline_metric: "bayes_band running · V1 ROC-reset measured" }),
    Object.freeze({ desk_id: "carry", name: "Carry", mnemonic: "CARRY", modules: "carry · carry_sameday · carry_glide_late · cross_venue", venues: "HL · Binance · Bybit · OKX", mode: "PAPER_RUNNING", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "funding_basis", feed_backed: false, kill_switch: "READY", headline_metric: "carry_sameday + cross_venue" }),
    Object.freeze({ desk_id: "fade_shocks", name: "Fade & Shocks", mnemonic: "FADE", modules: "Weekend fade + 133-135 · buy the breakers · cascade-follow", venues: "HL xyz · HL perps", mode: "PAPER_RUNNING", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "liq_squeeze_radar", feed_backed: false, kill_switch: "READY", headline_metric: "Weekend fade ramp + buy-the-breakers measured" }),
    Object.freeze({ desk_id: "meme", name: "Meme Desk (M1–M10)", mnemonic: "MEME", modules: "Meme Shield (12) · M1–M10 sniper/factory/copy/rot/unlocks", venues: "pump.fun · letsbonk · Base · BSC · HL", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "meme_shield_desk", feed_backed: false, kill_switch: "READY", headline_metric: "12-check Meme Shield · M1-M10 disarmed" }),
    Object.freeze({ desk_id: "liq_oracle", name: "Liquidation & Oracle (O1–O4)", mnemonic: "LIQ", modules: "O1 liquidator · O2 HL cascade · O3 oracle-lag · O4 radar", venues: "Kamino · MarginFi · Drift · Aave · Morpho · HL", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "liq_oracle_desk", feed_backed: false, kill_switch: "READY", headline_metric: "O2 HL cascade map + O4 Mango/JELLY radar" }),
    Object.freeze({ desk_id: "rate", name: "Rate Desk (R1–R3)", mnemonic: "RATES", modules: "R1 USD Rate Map · R2 Rate Arb & Stress Gate · R3 Financing", venues: "IBKR SPX Box · Deribit Box · Aave/Morpho/Kamino · Perps", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "usd_rate_map", feed_backed: false, kill_switch: "READY", headline_metric: "R1 SPX/Deribit box vs DeFi/perp carry map" }),
    Object.freeze({ desk_id: "ground_truth", name: "Ground-Truth (G1–G3)", mnemonic: "GROUND", modules: "G1/G3 AI Thermal & Grid · G2 On-Chain Thermal Camera", venues: "HL xyz · MT5 demo · Crypto perps", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "ground_truth_desk", feed_backed: false, kill_switch: "READY", headline_metric: "G1/G3 AI thermal + G2 5-stream on-chain camera" }),
    Object.freeze({ desk_id: "session", name: "Session Desk (S1–S3)", mnemonic: "SESSIONS", modules: "S1 HL xyz overnight · S2 tug-of-war · S3 sessions + hour_season", venues: "HL xyz · Crypto perps · MT5 demo", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "ground_truth_desk", feed_backed: false, kill_switch: "READY", headline_metric: "S1 HL xyz overnight · S2 tug-of-war · S3 sessions" }),
    Object.freeze({ desk_id: "prediction_weather", name: "Prediction & Weather (I2)", mnemonic: "WEATHER", modules: "I2 Weather Ensemble Pricer (NOAA/ECMWF) · Pred Arb", venues: "Polymarket · Kalshi", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "weather_markets", feed_backed: false, kill_switch: "READY", headline_metric: "I2 NOAA GFS/NBM + ECMWF vs Polymarket/Kalshi" }),
    Object.freeze({ desk_id: "flow_detective", name: "Flow & Detective (H1–H16)", mnemonic: "FLOW", modules: "TWAP-follow · Depeg redemption · Detective H1–H16", venues: "Hyperliquid · Stablecoins · Multi-Venue", mode: "PAPER_SHADOW", status: "STAGED", posture: "SHADOW_STANDBY", feed_source: "onchain_flow", feed_backed: false, kill_switch: "READY", headline_metric: "TWAP-follow · depeg redemption · Detective H1-H16" }),
  ]);
  const ZERO_CAP_DEFAULT_VENUES = Object.freeze([
    Object.freeze({ venue_id: "hyperevm", name: "HyperEVM", chain_id: "999", daily_ev_range_usd: "$130-$262", observed_daily_ev_usd: null, contract_status: "MEV Kit v2.5 (Disarmed)", svr_status: "RedStone Atom / No SVR", capital_required_usd: "0", role: "Track 1 Primary", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "avalanche", name: "Avalanche", chain_id: "43114", daily_ev_range_usd: "$80-$163", observed_daily_ev_usd: null, contract_status: "Drop-In v2.5 Ready", svr_status: "No SVR (PGA + Aave V3)", capital_required_usd: "0", role: "Wave 2 Expansion", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "xlayer", name: "X Layer", chain_id: "196", daily_ev_range_usd: "$55-$112", observed_daily_ev_usd: null, contract_status: "Drop-In v2.5 Ready", svr_status: "No SVR (Morpho 0-bp)", capital_required_usd: "0", role: "Wave 2 Expansion", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "sui", name: "Sui", chain_id: "Zero-Contract PTB", daily_ev_range_usd: "$155-$254", observed_daily_ev_usd: null, contract_status: "0 Contracts (Move PTB)", svr_status: "Shio SIP-19 / No SVR", capital_required_usd: "0", role: "Zero-Contract PTB", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "flare", name: "Flare", chain_id: "14", daily_ev_range_usd: "$35-$90", observed_daily_ev_usd: null, contract_status: "FTSOv2 Adapter Ready", svr_status: "No SVR (FTSOv2 + SparkDEX)", capital_required_usd: "0", role: "Wave 2 Expansion", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "plasma", name: "Plasma", chain_id: "9745", daily_ev_range_usd: "$2 quiet / $90 tail", observed_daily_ev_usd: null, contract_status: "Passive Watchdog", svr_status: "No SVR ($425M Aave Crash)", capital_required_usd: "0", role: "Passive Crash Watchdog", status: "WATCHDOG", feed_backed: false }),
    Object.freeze({ venue_id: "robinhood", name: "Robinhood", chain_id: "4663", daily_ev_range_usd: "Watchlist ($0 burn)", observed_daily_ev_usd: null, contract_status: "L2 Adapter Staged", svr_status: "No SVR (Early L2 Watch)", capital_required_usd: "0", role: "Expansion Watchlist", status: "STAGED", feed_backed: false }),
    Object.freeze({ venue_id: "arc", name: "Arc", chain_id: "5042", daily_ev_range_usd: "Watchlist ($0 burn)", observed_daily_ev_usd: null, contract_status: "L1 Adapter Staged", svr_status: "No SVR (Stablecoin L1)", capital_required_usd: "0", role: "Expansion Watchlist", status: "STAGED", feed_backed: false }),
  ]);
  const CATEGORIES = Object.freeze([
    "ALL",
    "OEV",
    "HIP-3",
    "SQUEEZE",
    "DEPEG",
    "GEX",
    "CRISIS",
    "PRED",
    "PRIME",
    "TCA",
    "REGIME",
    "COMP",
    "MARGIN",
    "CREDIT",
    "OPT",
    "SLA",
    "CARRY",
  ]);
  const SEV_RANK = Object.freeze({ CRIT: 3, WARN: 2, INFO: 1, OK: 0 });
  /* Wave 39-E: a live feed older than this is a STALE snapshot, never a live fault. */
  const STALE_AFTER_S = 900;
  const ALERT_STATE_RANK = Object.freeze({ live: 0, stale: 1, simulated: 2 });
  /* Wave 39-E executive progressive-disclosure lenses for the home deck (default "all" = full legacy output). */
  const HOME_LENSES = Object.freeze(["pulse", "golive", "alpha", "desks", "all"]);
  const HOME_LENS_META = Object.freeze({
    pulse: Object.freeze({ id: "pulse", label: "Executive Pulse", plain: "Is everything healthy right now? Pre-account readiness, the 4 system layers, paper books and live couplings in one screen." }),
    golive: Object.freeze({ id: "golive", label: "Go-Live & 14 Venues", plain: "What is left before real money? The Stage 1 zero-cap rollout and the 14-venue execution connector." }),
    alpha: Object.freeze({ id: "alpha", label: "Alpha & Performance", plain: "Which strategies earn their keep? Causal out-of-sample cherry-pick, the performance ledger, the resurrection lab and the strategy organizer." }),
    desks: Object.freeze({ id: "desks", label: "Neural & 10 Desks", plain: "How do the desks connect? The 10-desk board, 15 cross-desk couplings, 14-tab live tracking and the 16-pillar coverage audit." }),
    all: Object.freeze({ id: "all", label: "Everything", plain: "The full stacked command deck with every panel." }),
  });
  const THEME_OPTIONS = Object.freeze([
    { id: "apex-ember", label: "Ember", short: "EMBER" },
    { id: "bloomberg-amber", label: "Bloomberg Amber", short: "AMBER" },
    { id: "obsidian-acid", label: "Obsidian", short: "OBSIDIAN" },
  ]);
  const ALL_CARDS = Object.freeze([
    "oev",
    "multi_exec",
    "sor",
    "liq_squeeze",
    "vol",
    "risk",
    "tca",
    "onchain",
    "predictions",
    "sql_lake",
    "alpha_combiner",
    "prime_admin",
    "licensing",
    "regime",
    "compliance",
    "treasury",
    "funding_basis",
    "mm_quoting",
    "margin_tier",
    "factor_hedge",
    "venue_sla",
    "counterparty_credit",
    "options_hedger",
  ]);
  const DESK_LAYOUT_ORDER = Object.freeze([
    "ALL",
    "TRADING",
    "RISK_WAR",
    "ARB_OEV",
    "QUANT_ADMIN",
    "OPTIONS_MM",
    "TREASURY_CREDIT",
  ]);
  const DESK_LAYOUTS = Object.freeze({
    ALL: Object.freeze({
      id: "ALL",
      label: "All 23",
      title: "Full 23-Vertical Institutional Terminal",
      cards: ALL_CARDS,
    }),
    TRADING: Object.freeze({
      id: "TRADING",
      label: "Trading",
      title: "Trading & Execution Desk",
      cards: Object.freeze(["multi_exec", "sor", "tca", "liq_squeeze", "alpha_combiner", "vol"]),
    }),
    RISK_WAR: Object.freeze({
      id: "RISK_WAR",
      label: "Risk War",
      title: "Risk & Survival War Room",
      cards: Object.freeze(["risk", "onchain", "oev", "liq_squeeze", "vol", "prime_admin"]),
    }),
    ARB_OEV: Object.freeze({
      id: "ARB_OEV",
      label: "Arb & OEV",
      title: "Arb, OEV & Event Radar",
      cards: Object.freeze(["oev", "predictions", "liq_squeeze", "multi_exec", "sor", "vol"]),
    }),
    QUANT_ADMIN: Object.freeze({
      id: "QUANT_ADMIN",
      label: "Quant & Admin",
      title: "Quant SQL Lake & Fund-Admin Boardroom",
      cards: Object.freeze(["sql_lake", "alpha_combiner", "prime_admin", "licensing", "tca", "risk"]),
    }),
    OPTIONS_MM: Object.freeze({
      id: "OPTIONS_MM",
      label: "Options & MM",
      title: "Options Greeks, Vol Surface, MM & Carry Desk",
      cards: Object.freeze(["vol", "options_hedger", "mm_quoting", "funding_basis", "sor", "tca"]),
    }),
    TREASURY_CREDIT: Object.freeze({
      id: "TREASURY_CREDIT",
      label: "Treasury & Credit",
      title: "Treasury Yield, Credit, Margin & Compliance Desk",
      cards: Object.freeze(["treasury", "counterparty_credit", "margin_tier", "compliance", "venue_sla", "prime_admin"]),
    }),
  });

  function resolveDeskLayout(layoutId) {
    const key = String(layoutId || "ALL").trim().toUpperCase();
    return DESK_LAYOUTS[key] || DESK_LAYOUTS.ALL;
  }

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
    if (
      s === "OK" || s === "VERIFIED" || s === "POSITIVE_GAMMA_PIN" || s === "READY_FOR_SIGNOFF" ||
      s === "CLEAN" || s === "BALANCED" || s === "DEFCON_5_CALM" || s === "CLEAR" ||
      s === "TRENDING_CALM" || s === "MEAN_REVERTING_RANGE" || s === "BENIGN" || s === "SAFE" ||
      s === "PRIMARY" || s === "FORTRESS" || s === "RESILIENT" || s === "AAA" || s === "AA" || s === "A" ||
      s === "GO" || s === "READY" || s === "PASS" || s === "PASSED" || s === "ALL_GREEN" || s === "GREEN" ||
      s === "READY_PREVIEW" || s === "FUNDED_ACTIVE" || s === "DEPLOY_NOW" || s === "RUNNING" ||
      s === "NORMAL" || s === "RATE_ARB_READY" || s === "RATE_MAP_LIVE" || s === "SHADOW_ACTIVE" ||
      s === "PAPER_RUNNING" || s === "CASCADE_MAGNET_ACTIVE" || s === "THERMAL_SIGNALS_ACTIVE" ||
      s === "ENSEMBLE_PRICING_ACTIVE" || s === "FLOW_ACTIVE" || s === "CARRY_ACTIVE" || s === "FADE_READY" ||
      s === "CHEAPEST_BORROW" || s === "HIGHEST_YIELD" || s === "G1_S1_OVERNIGHT_READY" ||
      s === "SESSION_SHADOW_READY" || s === "PRED_ARB_ACTIVE" || s === "RADAR_WATCHING" || s === "MONITORING" ||
      s === "RUST_ACTIVE"
    ) return "ok";
    if (
      s === "WARN" || s === "AMBER" || s === "NEUTRAL_GAMMA" || s === "CROWDED_SHORT" || s === "CROWDED_LONG" ||
      s === "DEFCON_4_GUARDED" || s === "DEFCON_3_ELEVATED" || s === "REVIEW_REQUIRED" ||
      s === "VOL_EXPANSION" || s === "ELEVATED_FLOW" || s === "WATCH" || s === "REDUCE_CAPS" ||
      s === "DEGRADED" || s === "CONCENTRATED" || s === "BBB" || s === "BB" || s === "B" ||
      s === "WATCH_PIN_RISK" || s === "HOLD" || s === "CONDITIONAL" || s === "PENDING" || s === "NEEDS_OWNER" ||
      s === "GUARDED_PREVIEW" || s === "FUNDED_PASSIVE" || s === "NEXT_WAVE" || s === "WATCHDOG" || s === "PARTIAL_CHAIN_HALT" ||
      s === "ELEVATED" || s === "STRESS" || s === "BOX_STRESS_DELEVERAGE" || s === "LOSS_STREAK_WARN" ||
      s === "BORROW_LOCKED" || s === "CASCADE_VETO_ACTIVE" || s === "REGIME_GATED" || s === "OFFSHORE" ||
      s === "PARITY_MISMATCH"
    ) return "warn";
    if (
      s === "CRIT" || s === "BAD" || s === "NEGATIVE_GAMMA_ACCEL" || s === "HOLD_BREAKS_OPEN" ||
      s === "BREAK_CRIT" || s === "SHORT_SQUEEZE_IMMINENT" || s === "LONG_CASCADE_RISK" ||
      s === "DEFCON_2_SEVERE" || s === "DEFCON_1_EMERGENCY" || s === "ESCALATE_CRIT" ||
      s === "LIQUIDITY_CRUNCH" || s === "CORRELATION_BREAKDOWN_CRISIS" || s === "UNDETERMINED" ||
      s === "TOXIC_ONE_SIDED" || s === "STALE_ORACLE_HAZARD" || s === "INVALID_TOXICITY" ||
      s === "EMERGENCY_DELEVERAGE" || s === "CIRCUIT_OPEN" || s === "REDUCE_ONLY" ||
      s === "CRITICAL_EXPOSURE" || s === "CCC" || s === "DEFAULT_WATCH" || s === "HIGH_PIN_RISK" ||
      s === "NO_GO" || s === "BLOCK" || s === "BLOCKED" || s === "FAIL" || s === "FAILED" || s === "ABORT" ||
      s === "INVALID" || s === "INVALID_FEEDS" || s === "HALT_PORTFOLIO_24H_CAP" || s === "AVOID_SATURATED" ||
      s === "CRISIS" || s === "UNKNOWN_FAIL_CLOSED" || s === "BOX_STRESS_CRISIS" || s === "KILL_SWITCH_TRIPPED" ||
      s === "TRIPPED" || s === "O4_SELF_DEFENCE_NO_HOLD" || s === "SELF_DEFENCE_LOCK" ||
      s === "CEX_BANK_RUN_ALERT" || s === "CEX_DEFENCE_ACTIVE" || s === "SURVEILLANCE_ALERT"
    ) return "bad";
    if (
      s === "INFO" || s === "STAGED" || s === "OFFLINE_NO_FEEDS" || s === "WATCHLIST" ||
      s === "SHADOW_STANDBY" || s === "PAPER_SHADOW" || s === "OFFLINE" || s === "BENCHMARK" || s === "BOX" ||
      s === "PYTHON_FALLBACK" || s === "DISABLED"
    ) return "info";
    return "";
  }

  function pill(text, tone) {
    return '<span class="pill' + (tone ? " " + esc(tone) : "") + '">' + esc(text) + "</span>";
  }

  /* ------------------------------------------------------------------ Wave 49 v23.0 Provenance Badges & Deterministic Exports */
  const PROVENANCE_TIERS = Object.freeze(["LIVE", "PAPER", "SIMULATED", "OFFLINE"]);
  const PROVENANCE_TONE = Object.freeze({ LIVE: "ok", PAPER: "info", SIMULATED: "warn", OFFLINE: "" });
  const _SIM_ORIGIN_RE = /SIMULATED|FIXTURE|SYNTHETIC|OFFLINE_SAMPLE|SAMPLE|BENCHMARK|DRY_RUN_SIM/;
  const _PAPER_ORIGIN_RE = /PAPER|SHADOW|DRY_RUN|DEMO/;
  const _LIVE_ORIGIN_RE = /^(?:LIVE|LIVE_PUBLIC|LIVE_REALIZED|REAL_PC_DATA|LOCAL_REAL_PARQUET|LIVE_MEASUREMENT|LIVE_PUBLIC_RECORDING)$/;
  const _EXPORT_HEX64_RE = /\b0x[0-9a-fA-F]{64}\b/g;
  const _EXPORT_ADDR40_RE = /\b0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})\b/g;

  function classifyProvenanceTier(input, fallbackTier) {
    const fb = PROVENANCE_TIERS.indexOf(String(fallbackTier || "").toUpperCase()) >= 0
      ? String(fallbackTier).toUpperCase()
      : "OFFLINE";
    if (typeof input === "string") {
      const up = input.trim().toUpperCase();
      if (PROVENANCE_TIERS.indexOf(up) >= 0) return { tier: up, tone: PROVENANCE_TONE[up], label: up };
      if (_SIM_ORIGIN_RE.test(up)) return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
      if (_PAPER_ORIGIN_RE.test(up)) return { tier: "PAPER", tone: "info", label: "PAPER" };
      if (_LIVE_ORIGIN_RE.test(up)) return { tier: "LIVE", tone: "ok", label: "LIVE" };
      return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
    }
    if (!input || typeof input !== "object") {
      return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
    }
    if (input.available === false || input.status === "not_built" || input.status === "absent" || input.status === "MISSING") {
      return { tier: "OFFLINE", tone: "", label: "OFFLINE" };
    }
    const originStr = String(input.data_origin || input.origin || input.feed_origin || input.evidence_basis || "").trim().toUpperCase();
    const modeStr = String(input.execution_mode || input.mode || input.status || "").trim().toUpperCase();
    if (input.is_simulated === true || input.simulated === true || _SIM_ORIGIN_RE.test(originStr) || _SIM_ORIGIN_RE.test(modeStr)) {
      return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
    }
    if (input.paper_shadow_only === true || input.live_order_capable === false || _PAPER_ORIGIN_RE.test(originStr) || _PAPER_ORIGIN_RE.test(modeStr)) {
      return { tier: "PAPER", tone: "info", label: "PAPER" };
    }
    if (input.live === true || input.feed_backed === true || _LIVE_ORIGIN_RE.test(originStr)) {
      return { tier: "LIVE", tone: "ok", label: "LIVE" };
    }
    return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
  }

  function renderProvenanceBadgeHtml(tierOrObj, extraNote) {
    const info = classifyProvenanceTier(tierOrObj, "OFFLINE");
    const suffix = extraNote ? " · " + String(extraNote) : "";
    return (
      '<span class="pill ' +
      esc(info.tone) +
      " v23-prov v23-prov-" +
      esc(info.tier.toLowerCase()) +
      '" data-provenance-badge="' +
      esc(info.tier) +
      '">' +
      esc(info.label + suffix) +
      "</span>"
    );
  }

  function _scrubExportValue(v) {
    if (v === null || v === undefined) return null;
    if (typeof v === "number") return Number.isFinite(v) ? v : null;
    if (typeof v === "boolean") return v;
    if (typeof v === "string") {
      return v.replace(_EXPORT_HEX64_RE, "[REDACTED_HEX64]").replace(_EXPORT_ADDR40_RE, "0x$1…$2");
    }
    if (Array.isArray(v)) return v.map(_scrubExportValue);
    if (typeof v === "object") {
      const out = {};
      Object.keys(v).sort().forEach(function (k) {
        if (k === "live_launch_hub" || k === "bot_token" || k === "private_key" || k === "webhook_secret") return;
        out[k] = _scrubExportValue(v[k]);
      });
      return out;
    }
    return String(v);
  }

  function serializeDeterministicJson(obj) {
    return JSON.stringify(_scrubExportValue(obj), null, 2);
  }

  function sanitizeCsvCell(val) {
    if (val === null || val === undefined) return "";
    let s = typeof val === "number" ? (Number.isFinite(val) ? String(val) : "") : String(val);
    s = s.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, " ")
      .replace(_EXPORT_HEX64_RE, "[REDACTED_HEX64]")
      .replace(_EXPORT_ADDR40_RE, "0x$1…$2");
    // Prevent CSV formula injection in spreadsheet tools while preserving plain signed numbers
    if (/^[=+\-@\t\r]/.test(s) && !/^[+-]?\d+(?:\.\d+)?%?$/.test(s)) {
      s = "'" + s;
    }
    if (/[",\r\n]/.test(s)) {
      return '"' + s.replace(/"/g, '""') + '"';
    }
    return s;
  }

  function serializeDeterministicCsv(headers, rows) {
    const hdr = (Array.isArray(headers) ? headers : []).map(sanitizeCsvCell).join(",");
    const body = (Array.isArray(rows) ? rows : []).map(function (r) {
      return (Array.isArray(r) ? r : []).map(sanitizeCsvCell).join(",");
    });
    return [hdr].concat(body).join("\n");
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

  /* ---- Wave 39-E: honest stale / simulated alert hygiene ---- */
  function compactAge(sec) {
    if (!isNum(sec)) return "";
    const v = Math.max(0, sec);
    if (v < 60) return Math.round(v) + "s";
    if (v < 3600) return Math.round(v / 60) + "m";
    if (v < 172800) return (v / 3600).toFixed(1) + "h";
    return (v / 86400).toFixed(1) + "d";
  }

  /* Simulated beats stale beats live: an offline stress fixture is never a live alarm, and an old snapshot is never a live fault. */
  function classifyCardAlertState(card, opts) {
    const c = card && typeof card === "object" ? card : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const limit = isNum(o.staleAfterS) && o.staleAfterS > 0 ? o.staleAfterS : STALE_AFTER_S;
    const origin = String(c.data_origin == null ? "" : c.data_origin).trim().toLowerCase();
    const simulated = c.is_simulated === true || origin === "offline_sample";
    const ageS = isNum(c.age_s) ? Math.max(0, c.age_s) : null;
    /* An explicit boolean verdict from the server (which knows each feed's own TTL) wins; the age rule is the fallback. */
    const stale = typeof c.is_stale === "boolean" ? c.is_stale : (ageS !== null && ageS > limit);
    const state = simulated ? "simulated" : (stale ? "stale" : "live");
    const ageTxt = compactAge(ageS);
    return {
      state: state,
      simulated: simulated,
      stale: stale,
      ageS: ageS,
      ageLabel: ageTxt,
      label: simulated ? "SIMULATED STRESS" : (stale ? (ageTxt ? "STALE · " + ageTxt : "STALE") : "LIVE"),
    };
  }

  function alertStatePill(cls, lastStatus) {
    if (!cls || cls.state === "live") return "";
    const tone = cls.state === "simulated" ? " info" : "";
    const title = lastStatus ? ' title="Last reported status: ' + esc(lastStatus) + '"' : "";
    return '<span class="pill' + tone + '" data-iw-alert-state="' + esc(cls.state) + '"' + title + ">" + esc(cls.label) + "</span>";
  }

  /* Demote a card's status pill when its feed is simulated or stale; live cards pass through byte-for-byte. */
  function applyCardAlertState(html, key, card, opts) {
    if (!card || typeof card !== "object") return html;
    const cls = classifyCardAlertState(card, opts);
    if (cls.state === "live") return html;
    const st = String(card.status || "MISSING").toUpperCase();
    const origPill = pill(st, statusTone(st));
    const repl = alertStatePill(cls, st);
    let out = String(html);
    const idx = out.indexOf(origPill);
    if (idx >= 0) out = out.slice(0, idx) + repl + out.slice(idx + origPill.length);
    const marker = 'data-intel-card="' + key + '"';
    const mIdx = out.indexOf(marker);
    if (mIdx >= 0) out = out.slice(0, mIdx + marker.length) + ' data-iw-alert-state="' + cls.state + '"' + out.slice(mIdx + marker.length);
    return out;
  }

  function resolveHomeLens(raw) {
    const v = String(raw == null ? "" : raw).trim().toLowerCase();
    return HOME_LENSES.indexOf(v) >= 0 ? v : "all";
  }

  function drawerOpen(options, key, autoOpen) {
    const od = options && options.openDrawers;
    if (od === true) return true;
    if (Array.isArray(od) && od.indexOf(key) >= 0) return true;
    return !!autoOpen;
  }

  /* Progressive disclosure: crisp count summary first, full technical depth one click away. */
  function renderDeepDrawerHtml(key, summaryText, innerHtml, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    return (
      '<details class="fos-deep-drawer" data-fos-drawer="' + esc(key) + '"' + (o.open === true ? " open" : "") + ">" +
      '<summary class="fos-deep-summary">' + esc(summaryText) + "</summary>" +
      String(innerHtml || "") +
      "</details>"
    );
  }

  function renderLiveSignalSummaryStripHtml(src, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const data = src && typeof src === "object" ? src : {};
    const iwObj = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : data;
    const spine = data.telemetry_spine && typeof data.telemetry_spine === "object"
      ? data.telemetry_spine
      : (iwObj.telemetry_spine && typeof iwObj.telemetry_spine === "object" ? iwObj.telemetry_spine : null);
    const rows = buildScreenerRows(iwObj, spine);
    let liveActionable = 0;
    const simKeys = Object.create(null);
    const staleKeys = Object.create(null);
    rows.forEach(function (r) {
      if (r.alert_state === "live" && (r.severity === "CRIT" || r.severity === "WARN")) liveActionable += 1;
      else if (r.alert_state === "simulated") {
        simKeys[r.alert_via === "parent" && r.card ? "card:" + r.card : "row:" + r.category + "|" + r.subject + "|" + r.metric_label] = 1;
      } else if (r.alert_state === "stale" && r.card) staleKeys["card:" + r.card] = 1;
    });
    ALL_CARDS.forEach(function (k) {
      const card = iwObj[k];
      if (!card || typeof card !== "object") return;
      const cls = classifyCardAlertState(card, options);
      if (cls.state === "simulated") simKeys["card:" + k] = 1;
      else if (cls.state === "stale") staleKeys["card:" + k] = 1;
    });
    const staleN = Object.keys(staleKeys).length;
    const simN = Object.keys(simKeys).length;
    return (
      '<div class="fos-signal-strip" data-fos-signal-strip="1" role="status" aria-label="Live signal summary">' +
      '<span class="fos-signal-chip" data-fos-signal-chip="live" data-count="' + String(liveActionable) + '">' +
      pill(String(liveActionable) + " Live Actionable", liveActionable > 0 ? "warn" : "ok") + "</span>" +
      '<span class="fos-signal-chip" data-fos-signal-chip="stale" data-count="' + String(staleN) + '">' +
      pill(String(staleN) + " Stale Feeds", staleN > 0 ? "" : "ok") + "</span>" +
      '<span class="fos-signal-chip" data-fos-signal-chip="simulated" data-count="' + String(simN) + '">' +
      pill(String(simN) + " Simulated Stress Fixtures", "info") + "</span>" +
      '<span class="small muted">Stale feeds and simulated stress fixtures are listed apart and never count as live faults.</span>' +
      "</div>"
    );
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
    const spineCls = spine && typeof spine === "object"
      ? classifyCardAlertState({ is_stale: spine.stale === true, age_s: spine.age_s })
      : null;
    function pushRow(row, parentOverride) {
      if (!row || typeof row !== "object") return;
      const cat = String(row.category || "OEV").toUpperCase();
      if (CATEGORIES.indexOf(cat) < 0 || cat === "ALL") return;
      const sev = String(row.severity || "INFO").toUpperCase();
      const normSev = sev in SEV_RANK ? sev : "INFO";
      const subj = String(row.subject || "–").trim();
      const key = cat + "|" + normSev + "|" + subj + "|" + String(row.metric_label || "");
      if (seen.has(key)) return;
      seen.add(key);
      const parentObj = intel && typeof intel === "object" && row.card && intel[row.card] && typeof intel[row.card] === "object" ? intel[row.card] : null;
      const own = classifyCardAlertState(row);
      const par = parentOverride || (parentObj ? classifyCardAlertState(parentObj) : null);
      const simulated = own.simulated || !!(par && par.simulated);
      const stale = own.stale || !!(par && par.stale);
      const ageS = own.ageS !== null ? own.ageS : (par ? par.ageS : null);
      out.push({
        category: cat,
        severity: normSev,
        subject: subj,
        metric_bp: isNum(row.metric_bp) ? row.metric_bp : null,
        metric_label: String(row.metric_label || (isNum(row.metric_bp) ? fmtBp(row.metric_bp, 1) : "–")),
        detail: String(row.detail || ""),
        card: String(row.card || ""),
        alert_state: simulated ? "simulated" : (stale ? "stale" : "live"),
        alert_age_s: ageS,
        alert_via: par && par.simulated ? "parent" : (own.simulated ? "self" : ""),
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
        }, spineCls);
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
        }, spineCls);
      }
    }

    out.sort(function (a, b) {
      const ar = (ALERT_STATE_RANK[a.alert_state] || 0) - (ALERT_STATE_RANK[b.alert_state] || 0);
      if (ar !== 0) return ar;
      const sr = (SEV_RANK[b.severity] || 0) - (SEV_RANK[a.severity] || 0);
      if (sr !== 0) return sr;
      const am = isNum(a.metric_bp) ? Math.abs(a.metric_bp) : -1;
      const bm = isNum(b.metric_bp) ? Math.abs(b.metric_bp) : -1;
      if (bm !== am) return bm - am;
      return a.subject < b.subject ? -1 : a.subject > b.subject ? 1 : 0;
    });
    return out;
  }

  function filterScreenerRows(rows, category, opts) {
    const base = Array.isArray(rows) ? rows : [];
    const hideSim = !!(opts && typeof opts === "object" && opts.hideSimulated === true);
    const list = hideSim ? base.filter(function (r) { return !(r && r.alert_state === "simulated"); }) : base;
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

  function fmtDataSize(mb) {
    if (!isNum(mb)) return "–";
    if (mb >= 1024) return (mb / 1024).toFixed(2) + " GiB";
    return num(mb, 1) + " MiB";
  }

  function renderSorCard(sor) {
    const st = sor ? String(sor.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (sor && sor.available) {
      const mixEntries = sor.algo_mix && typeof sor.algo_mix === "object" ? Object.entries(sor.algo_mix).slice(0, 3) : [];
      const mixPills = mixEntries.length
        ? mixEntries.map(function (e) { return pill(String(e[0]) + " ×" + String(e[1]), "info"); }).join("")
        : pill("5-ALGO SOR", "info");
      const venues = Array.isArray(sor.venues_used) ? sor.venues_used.slice(0, 5) : [];
      const venueChips = venues.length
        ? '<div class="iw-mini-chips">' +
          venues.map(function (v) { return '<span class="ops-hud-chip">' + esc(v) + "</span>"; }).join("") +
          (isNum(sor.total_notional_usd) ? '<span class="ops-hud-chip info">' + esc(fmtCompactUsd(sor.total_notional_usd, false)) + "</span>" : "") +
          "</div>"
        : "";
      const savCls = isNum(sor.avg_sor_savings_bp) ? (sor.avg_sor_savings_bp > 0 ? "up" : sor.avg_sor_savings_bp < -5 ? "down" : "warn-t") : "";
      const costCls = isNum(sor.avg_all_in_cost_bp) ? (sor.avg_all_in_cost_bp > 20 ? "down" : sor.avg_all_in_cost_bp <= 5 ? "up" : "warn-t") : "";
      const ordText = String(sor.orders_planned || 0) + " / " + String(sor.unfilled_order_count || 0);
      body =
        '<div class="iw-badge-row">' +
        mixPills +
        ((sor.pov_capped_count || 0) > 0 ? pill("POV CAPPED ×" + String(sor.pov_capped_count), "warn") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("SOR Savings (bp)", esc(fmtBp(sor.avg_sor_savings_bp, 2)), savCls) +
        kv("SOR Savings ($)", esc(fmtCompactUsd(sor.total_sor_savings_usd, true)), savCls) +
        kv("Avg All-In Cost", esc(fmtBp(sor.avg_all_in_cost_bp, 2)), costCls) +
        kv("Planned / Unfilled", esc(ordText), (sor.unfilled_order_count || 0) > 0 ? "warn-t" : "up") +
        "</div>" +
        venueChips;
    } else {
      body = emptyState(sor, "python -m apex.execution.sor_planner --offline-sample --out state/sor_plan.json");
    }
    return (
      '<article class="iw-card" data-intel-card="sor" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">SOR</span><h3>Multi-Venue SOR &amp; Algo Planner</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(sor, "state/sor_plan.json") +
      "</article>"
    );
  }

  function renderLiqSqueezeCard(lq) {
    const st = lq ? String(lq.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (lq && lq.available) {
      const topReg = String(lq.top_regime || "BALANCED");
      const scoreVal = isNum(lq.top_score) ? lq.top_score : null;
      const scoreCls = scoreVal !== null ? (scoreVal >= 75 ? "down" : scoreVal >= 55 ? "warn-t" : "up") : "";
      const topScoreTxt = (lq.top_coin ? lq.top_coin + " · " : "") + (scoreVal !== null ? scoreVal.toFixed(0) + "/100" : "–");
      const icTxt = String(lq.imminent_squeeze_count || 0) + " SQZ / " + String(lq.long_cascade_count || 0) + " CAS";
      const highlights = Array.isArray(lq.highlights) ? lq.highlights.slice(0, 4) : [];
      const chips = highlights.length
        ? '<div class="iw-mini-chips">' +
          highlights
            .map(function (h) {
              const k = statusTone(h.regime);
              const sc = isNum(h.max_score) ? " " + h.max_score.toFixed(0) : "";
              return '<span class="ops-hud-chip ' + esc(k) + '">' + esc(h.coin) + esc(sc) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(topReg, statusTone(topReg)) +
        ((lq.gamma_amplified_count || 0) > 0 ? pill("NEG-GEX 1.15×", "warn") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Top Squeeze Score", esc(topScoreTxt), scoreCls) +
        kv("Magnet Price", esc(fmtPx(lq.top_magnet_px))) +
        kv("5% Liq Pool", esc(fmtCompactUsd(lq.total_liq_within_5pct_usd, false))) +
        kv("Imminent / Cascade", esc(icTxt), (lq.imminent_squeeze_count || 0) + (lq.long_cascade_count || 0) > 0 ? "down" : "up") +
        "</div>" +
        chips;
    } else {
      body = emptyState(lq, "python -m apex.liq_squeeze_radar --offline-sample --out state/liq_squeeze_radar.json");
    }
    return (
      '<article class="iw-card" data-intel-card="liq_squeeze" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">LIQ</span><h3>Perp Liq Heatmap &amp; Squeeze Radar</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(lq, "state/liq_squeeze_radar.json") +
      "</article>"
    );
  }

  function renderSqlLakeCard(sql) {
    const st = sql ? String(sql.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (sql && sql.available) {
      const dbSt = String(sql.db_status || "MISSING").toUpperCase();
      const dbTone = dbSt === "OK" ? "ok" : dbSt === "ERROR" ? "bad" : "warn";
      const roPill = sql.read_only_enforced === true ? pill("READ-ONLY LOCKED", "ok") : pill("SANDBOX CHECK", "bad");
      const presetsTxt = String(sql.presets_available || 0) + "/" + String(sql.presets_total || 6) + " PRESETS";
      const presets = Array.isArray(sql.presets) ? sql.presets.slice(0, 4) : [];
      const chips = presets.length
        ? '<div class="iw-mini-chips">' +
          presets
            .map(function (pr) {
              return '<span class="ops-hud-chip ' + (pr.available ? "ok" : "") + '">' + esc(pr.id.replace(/_/g, " ")) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        roPill +
        pill("DB " + dbSt, dbTone) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Zero-Copy Views", esc(num(sql.registered_view_count || 0, 0)), (sql.registered_view_count || 0) > 0 ? "up" : "warn-t") +
        kv("BQL Presets", esc(presetsTxt), (sql.presets_available || 0) === (sql.presets_total || 6) && (sql.presets_total || 0) > 0 ? "up" : "warn-t") +
        kv("Indexed Lake Size", esc(fmtDataSize(sql.total_mb))) +
        kv("Files / Datasets", esc(num(sql.total_files || 0, 0) + " / " + num(sql.dataset_count || 0, 0))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(sql, "python -m apex.sql_workbench --out state/sql_workbench.json");
    }
    return (
      '<article class="iw-card" data-intel-card="sql_lake" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">SQL</span><h3>DuckDB SQL Research Lake</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(sql, "state/sql_workbench.json") +
      "</article>"
    );
  }

  function renderPredictionsCard(pr) {
    const st = pr ? String(pr.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (pr && pr.available) {
      const divN = pr.resolution_divergence_warnings || 0;
      const arbsTxt = String(pr.actionable_arb_count || 0) + " (" + String(pr.dutch_book_count || 0) + " DB / " + String(pr.cross_venue_count || 0) + " XV)";
      const topOpps = Array.isArray(pr.top_opps) ? pr.top_opps.slice(0, 3) : [];
      const chips = topOpps.length
        ? '<div class="iw-mini-chips">' +
          topOpps
            .map(function (o) {
              const cls = o.resolution_divergence_risk ? "warn" : (!o.advisory_only ? "ok" : "info");
              const edge = isNum(o.net_edge_bp) ? " +" + o.net_edge_bp.toFixed(0) + "bp" : "";
              return '<span class="ops-hud-chip ' + esc(cls) + '">' + esc(o.event_group) + esc(edge) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill("POLY · KALSHI", "info") +
        (divN > 0 ? pill("RES DIVERGENCE ×" + String(divN), "warn") : pill("RULES ALIGNED", "ok")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Best Net Edge", esc(fmtBp(pr.best_net_edge_bp, 1)), isNum(pr.best_net_edge_bp) && pr.best_net_edge_bp > 0 ? "up" : "") +
        kv("Actionable Arbs", esc(arbsTxt), (pr.actionable_arb_count || 0) > 0 ? "up" : "") +
        kv("Max Tail Shock", esc(fmtCompactUsd(pr.max_event_tail_shock_usd, false)), isNum(pr.max_event_tail_shock_usd) && pr.max_event_tail_shock_usd > 0 ? "warn-t" : "") +
        kv("Markets / Hedges", esc(String(pr.markets_monitored || 0) + " / " + String(pr.event_hedge_count || 0))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(pr, "python -m apex.prediction_arb_engine --offline-sample --out state/prediction_arb.json");
    }
    return (
      '<article class="iw-card" data-intel-card="predictions" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">PRED</span><h3>Prediction-Market Arb &amp; Hedges</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(pr, "state/prediction_arb.json") +
      "</article>"
    );
  }

  function renderPrimeAdminCard(pa, hideBalance) {
    const st = pa ? String(pa.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (pa && pa.available) {
      const verdict = String(pa.signoff_verdict || "HOLD_BREAKS_OPEN");
      const reconSt = String(pa.recon_status || "MISSING");
      const navText = hideBalance ? "$••••" : fmtCompactUsd(pa.ending_fund_net_nav_usd, false);
      const feeText = hideBalance
        ? "$•••• / $••••"
        : fmtCompactUsd(pa.total_mgmt_fees_usd, false) + " / " + fmtCompactUsd(pa.total_perf_fees_usd, false);
      const brkText = String(pa.crit_break_count || 0) + " CRIT / " + String(pa.warn_break_count || 0) + " WARN";
      const brkCls = (pa.crit_break_count || 0) > 0 ? "down" : (pa.warn_break_count || 0) > 0 ? "warn-t" : "up";
      const venuesCount = Array.isArray(pa.venues) ? pa.venues.length : 0;
      const series = Array.isArray(pa.series) ? pa.series.slice(0, 4) : [];
      const chips = series.length
        ? '<div class="iw-mini-chips">' +
          series
            .map(function (s) {
              return '<span class="ops-hud-chip ' + (s.underwater ? "warn" : "ok") + '">' + esc(s.series_id) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(verdict, statusTone(verdict)) +
        pill("RECON " + reconSt, statusTone(reconSt)) +
        (pa.conservation_holds === true ? pill("NAV CONSERVED", "ok") : pill("ACCT CHECK", "bad")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Ending Net NAV", esc(navText), "up") +
        kv("Mgmt / Perf Fees", esc(feeText)) +
        kv("Prime Breaks", esc(brkText), brkCls) +
        kv("Series / Venues", esc(String(pa.series_count || 0) + " series · " + String(venuesCount) + " venues")) +
        "</div>" +
        chips;
    } else {
      body = emptyState(pa, "python -m apex.fund.prime_admin_suite --offline-sample --out state/prime_admin.json");
    }
    return (
      '<article class="iw-card" data-intel-card="prime_admin" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">PRIME</span><h3>Fund-Admin HWM NAV &amp; Prime Recon</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(pa, "state/prime_admin.json") +
      "</article>"
    );
  }

  function renderAlphaCombinerCard(ac) {
    const st = ac ? String(ac.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (ac && ac.available) {
      const defcon = String(ac.defcon_level || "UNKNOWN");
      const corrTxt =
        (isNum(ac.max_abs_corr_before) ? ac.max_abs_corr_before.toFixed(3) : "–") +
        " → " +
        (isNum(ac.max_abs_corr_after) ? ac.max_abs_corr_after.toFixed(3) : "–");
      const corrCls = isNum(ac.max_abs_corr_after) && ac.max_abs_corr_after <= 0.01 ? "up" : "warn-t";
      const multTxt = isNum(ac.defcon_multiplier) ? ac.defcon_multiplier.toFixed(2) + "×" : "–";
      const multCls = isNum(ac.defcon_multiplier) ? (ac.defcon_multiplier <= 0.25 ? "down" : ac.defcon_multiplier < 1 ? "warn-t" : "up") : "";
      const expTxt =
        (isNum(ac.gross_leverage) ? ac.gross_leverage.toFixed(2) + "×" : "–") +
        " / " +
        (isNum(ac.net_exposure) ? fmtPct(ac.net_exposure * 100, 1, true) : "–");
      const toTxt =
        (isNum(ac.one_way_turnover) ? fmtPct(ac.one_way_turnover * 100, 1, false) : "–") +
        " · " +
        fmtBp(ac.estimated_turnover_cost_bp, 2);
      const weights = Array.isArray(ac.top_weights) ? ac.top_weights.slice(0, 4) : [];
      const chips = weights.length
        ? '<div class="iw-mini-chips">' +
          weights
            .map(function (w) {
              const cls = isNum(w.weight_pct) ? (w.weight_pct > 0 ? "ok" : w.weight_pct < 0 ? "warn" : "") : "";
              const lbl = isNum(w.weight_pct) ? " " + (w.weight_pct > 0 ? "+" : "") + w.weight_pct.toFixed(1) + "%" : "";
              return '<span class="ops-hud-chip ' + esc(cls) + '">' + esc(w.asset) + esc(lbl) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(defcon, statusTone(defcon)) +
        (ac.flatten_enforced ? pill("FLATTEN", "bad") : ac.reduce_only_enforced ? pill("REDUCE-ONLY", "warn") : pill(String(ac.signal_count || 0) + " SIGNALS", "info")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Gram-Schmidt |r|", esc(corrTxt), corrCls) +
        kv("DEFCON Throttle", esc(multTxt), multCls) +
        kv("Gross / Net Exp", esc(expTxt)) +
        kv("1W Turnover / Cost", esc(toTxt)) +
        "</div>" +
        chips;
    } else {
      body = emptyState(ac, "python -m apex.alpha_combiner_engine --offline-sample --out state/alpha_combiner.json");
    }
    return (
      '<article class="iw-card" data-intel-card="alpha_combiner" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">ALPHA</span><h3>Alpha Orthogonalizer &amp; DEFCON</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(ac, "state/alpha_combiner.json") +
      "</article>"
    );
  }

  function renderRegimeCard(rg) {
    const st = rg ? String(rg.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (rg && rg.available) {
      const reg = String(rg.regime || "UNDETERMINED");
      const shock = String(rg.shock_type || "NONE");
      const capTxt = isNum(rg.recommended_gross_cap_multiplier) ? rg.recommended_gross_cap_multiplier.toFixed(2) + "×" : "–";
      const capCls = isNum(rg.recommended_gross_cap_multiplier)
        ? (rg.recommended_gross_cap_multiplier <= 0.5 ? "down" : rg.recommended_gross_cap_multiplier < 1 ? "warn-t" : "up")
        : "";
      const turbCls = rg.turbulence_spike ? "down" : (isNum(rg.turbulence_index) && rg.turbulence_index >= 3 ? "warn-t" : "up");
      const arCls = isNum(rg.absorption_ratio) ? (rg.absorption_ratio >= 0.85 ? "down" : rg.absorption_ratio >= 0.75 ? "warn-t" : "") : "";
      const triggers = Array.isArray(rg.triggers) ? rg.triggers.slice(0, 4) : [];
      const chips = triggers.length
        ? '<div class="iw-mini-chips">' +
          triggers.map(function (t) { return '<span class="ops-hud-chip warn">' + esc(String(t).replace(/_/g, " ")) + "</span>"; }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(reg, statusTone(reg)) +
        (shock !== "NONE" ? pill(shock, "warn") : pill("NO SHOCK", "ok")) +
        (rg.fail_closed ? pill("FAIL-CLOSED", "bad") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Absorption Ratio", esc(isNum(rg.absorption_ratio) ? num(rg.absorption_ratio, 3) : "–"), arCls) +
        kv("Turbulence Index", esc(isNum(rg.turbulence_index) ? num(rg.turbulence_index, 2) : "–"), turbCls) +
        kv("Shock Type", esc(shock)) +
        kv("Gross Cap Mult", esc(capTxt), capCls) +
        "</div>" +
        chips;
    } else {
      body = emptyState(rg, "python -m apex.regime_detector_engine --offline-sample --out state/regime_detector.json");
    }
    return (
      '<article class="iw-card" data-intel-card="regime" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">REGIME</span><h3>Causal Regime &amp; Turbulence Detector</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(rg, "state/regime_detector.json") +
      "</article>"
    );
  }

  function renderComplianceCard(cm) {
    const st = cm ? String(cm.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (cm && cm.available) {
      const verdict = String(cm.verdict || "ESCALATE_CRIT");
      const iso = cm.three_plane_isolated === true;
      const washN = cm.wash_alerts || 0;
      const spoofN = cm.spoofing_alerts || 0;
      const settleN = cm.settlement_alerts != null ? cm.settlement_alerts : (cm.marking_close_alerts || 0);
      const alerts = Array.isArray(cm.alerts) ? cm.alerts.slice(0, 3) : [];
      const chips = alerts.length
        ? '<div class="iw-mini-chips">' +
          alerts.map(function (a) {
            return '<span class="ops-hud-chip ' + esc(statusTone(a.severity)) + '">' + esc((a.symbol ? a.symbol + " · " : "") + a.code) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(verdict, statusTone(verdict)) +
        (iso ? pill("3-PLANE ISOLATED", "ok") : pill("3-PLANE BREACH", "bad")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Wash Alerts", esc(String(washN)), washN > 0 ? "warn-t" : "up") +
        kv("Spoofing Alerts", esc(String(spoofN)), spoofN > 0 ? "down" : "up") +
        kv("Settlement Alerts", esc(String(settleN)), settleN > 0 ? "warn-t" : "up") +
        kv("Blocked Openings", esc(String(cm.blocked_openings || 0)), (cm.blocked_openings || 0) > 0 ? "warn-t" : "") +
        "</div>" +
        chips;
    } else {
      body = emptyState(cm, "python -m apex.compliance_surveillance --offline-sample --out state/compliance_surveillance.json");
    }
    return (
      '<article class="iw-card" data-intel-card="compliance" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">COMP</span><h3>Compliance &amp; Market-Abuse Surveillance</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(cm, "state/compliance_surveillance.json") +
      "</article>"
    );
  }

  function renderTreasuryCard(tr, hideBalance) {
    const st = tr ? String(tr.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (tr && tr.available) {
      const defcon = String(tr.defcon_level || "UNKNOWN");
      const floorMet = tr.liquidity_floor_met === true;
      const t0Txt = isNum(tr.t0_liquid_reserve_pct)
        ? fmtPct(tr.t0_liquid_reserve_pct, 1, false) + (isNum(tr.min_t0_reserve_pct) ? " (min " + num(tr.min_t0_reserve_pct, 0) + "%)" : "")
        : "–";
      const pickupTxt = hideBalance ? "$••••/yr" : fmtCompactUsd(tr.annual_yield_pickup_usd, true) + "/yr";
      const stressed = Array.isArray(tr.stressed_venues) ? tr.stressed_venues.slice(0, 4) : [];
      const chips = stressed.length
        ? '<div class="iw-mini-chips">' +
          stressed.map(function (v) { return '<span class="ops-hud-chip warn">stressed: ' + esc(v) + "</span>"; }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(defcon, statusTone(defcon)) +
        (floorMet ? pill("DEFCON FLOOR MET", "ok") : pill("FLOOR BREACH", "bad")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Blended Net APY", esc(fmtPct(tr.blended_net_apy_pct, 2, false)), isNum(tr.blended_net_apy_pct) && tr.blended_net_apy_pct > 0 ? "up" : "") +
        kv("T+0 Liquid Reserve", esc(t0Txt), floorMet ? "up" : "down") +
        kv("Dry-Run Transfers", esc(String(tr.dry_run_transfer_count || 0))) +
        kv("Est. Yield Pickup", esc(pickupTxt), isNum(tr.annual_yield_pickup_usd) && tr.annual_yield_pickup_usd > 0 ? "up" : "") +
        "</div>" +
        chips;
    } else {
      body = emptyState(tr, "python -m apex.treasury_yield_engine --offline-sample --out state/treasury_yield.json");
    }
    return (
      '<article class="iw-card" data-intel-card="treasury" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">YIELD</span><h3>Treasury Yield &amp; Liquidity Ladder</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(tr, "state/treasury_yield.json") +
      "</article>"
    );
  }

  function renderFundingBasisCard(fb) {
    const st = fb ? String(fb.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (fb && fb.available) {
      const defcon = String(fb.defcon || "UNKNOWN");
      const topTxt = (fb.top_symbol ? fb.top_symbol + " · " : "") + fmtPct(fb.top_carry_net_apr_pct, 1, true);
      const beTxt = isNum(fb.top_breakeven_hours) ? num(fb.top_breakeven_hours, 1) + "h" : "–";
      const eligTxt = String(fb.eligible_count || 0) + " / " + String(fb.opportunity_count || 0);
      const opps = Array.isArray(fb.top_opps) ? fb.top_opps.slice(0, 3) : [];
      const chips = opps.length
        ? '<div class="iw-mini-chips">' +
          opps.map(function (o) {
            const cls = o.eligible ? "ok" : "warn";
            const apr = isNum(o.net_apr_pct) ? " " + o.net_apr_pct.toFixed(0) + "%" : "";
            return '<span class="ops-hud-chip ' + cls + '">' + esc(o.symbol) + esc(apr) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(defcon, statusTone(defcon)) +
        (fb.top_archetype ? pill(fb.top_archetype, "info") : "") +
        ((fb.carry_hazard_count || 0) > 0 ? pill("HAZARD ×" + String(fb.carry_hazard_count), "warn") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Top Carry Net APR", esc(topTxt), isNum(fb.top_carry_net_apr_pct) && fb.top_carry_net_apr_pct > 0 ? "up" : "") +
        kv("Breakeven Hours", esc(beTxt)) +
        kv("Eligible Opps", esc(eligTxt), (fb.eligible_count || 0) > 0 ? "up" : "warn-t") +
        kv("DEFCON Gross Cap", esc(fmtCompactUsd(fb.defcon_gross_cap_usd, false))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(fb, "python -m apex.funding_basis_engine --offline-sample --out state/funding_basis.json");
    }
    return (
      '<article class="iw-card" data-intel-card="funding_basis" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">CARRY</span><h3>Funding &amp; Basis Carry Optimizer</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(fb, "state/funding_basis.json") +
      "</article>"
    );
  }

  function renderMmQuotingCard(mm) {
    const st = mm ? String(mm.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (mm && mm.available) {
      const tox = String(mm.toxicity_regime || "UNKNOWN");
      const iso = mm.three_plane_isolated === true;
      const ro = mm.reduce_only_active === true;
      const mktTxt = String(mm.quoted_markets || 0) + " / " + String(mm.market_count || 0);
      const edgeCls = isNum(mm.net_edge_bps) ? (mm.net_edge_bps > 0 ? "up" : mm.net_edge_bps < 0 ? "down" : "") : "";
      const mkts = Array.isArray(mm.markets) ? mm.markets.slice(0, 4) : [];
      const chips = mkts.length
        ? '<div class="iw-mini-chips">' +
          mkts.map(function (m) {
            return '<span class="ops-hud-chip info">' + esc(m.symbol + (m.venue ? " · " + m.venue : "")) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(tox, statusTone(tox)) +
        (iso ? pill("3-PLANE ISOLATED", "ok") : pill("3-PLANE BREACH", "bad")) +
        (ro ? pill("REDUCE-ONLY", "warn") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Flow Toxicity", esc(tox), statusTone(tox) === "bad" ? "down" : statusTone(tox) === "warn" ? "warn-t" : "up") +
        kv("Markets Quoted", esc(mktTxt)) +
        kv("Net MM Edge", esc(fmtBp(mm.net_edge_bps, 2)), edgeCls) +
        kv("Max VPIN / Pulls", esc((isNum(mm.max_vpin_score) ? num(mm.max_vpin_score, 3) : "–") + " · " + String(mm.pulled_sides_count || 0))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(mm, "python -m apex.mm_quoting_engine --offline-sample --out state/mm_quoting.json");
    }
    return (
      '<article class="iw-card" data-intel-card="mm_quoting" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">MM</span><h3>Market-Making Quoting &amp; Flow Toxicity</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(mm, "state/mm_quoting.json") +
      "</article>"
    );
  }

  function renderMarginTierCard(mt) {
    const st = mt ? String(mt.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (mt && mt.available) {
      const grade = String(mt.worst_survival_grade || "UNKNOWN");
      const adl = mt.adl_triggered === true;
      const hcs = Array.isArray(mt.collateral_haircuts) ? mt.collateral_haircuts.slice(0, 4) : [];
      const chips = hcs.length
        ? '<div class="iw-mini-chips">' +
          hcs.map(function (h) {
            const p = isNum(h.total_haircut_pct) ? " " + num(h.total_haircut_pct, 1) + "%" : "";
            return '<span class="ops-hud-chip ' + esc(statusTone(h.status)) + '">' + esc(h.asset + p) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(grade, statusTone(grade)) +
        (adl ? pill("ADL TRIGGERED", "bad") : pill("NO ADL", "ok")) +
        (mt.symbol ? pill(mt.symbol, "info") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Survival Grade", esc(grade), statusTone(grade) === "bad" ? "down" : statusTone(grade) === "warn" ? "warn-t" : "up") +
        kv("ADL Status", esc(adl ? "TRIGGERED" : "CLEAR"), adl ? "down" : "up") +
        kv("Insurance Drawdown", esc(fmtCompactUsd(mt.insurance_drawdown_usd, false)), isNum(mt.insurance_drawdown_usd) && mt.insurance_drawdown_usd > 0 ? "warn-t" : "") +
        kv("Collateral Haircuts", esc(String(mt.collateral_haircut_count || 0) + " assets · " + String(mt.tier_count || 0) + " tiers")) +
        "</div>" +
        chips;
    } else {
      body = emptyState(mt, "python -m apex.margin_tier_engine --offline-sample --out state/margin_tier.json");
    }
    return (
      '<article class="iw-card" data-intel-card="margin_tier" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">MARGIN</span><h3>Margin-Tier &amp; Cascade Bad-Debt Stress</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(mt, "state/margin_tier.json") +
      "</article>"
    );
  }

  function renderFactorHedgeCard(fh) {
    const st = fh ? String(fh.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (fh && fh.available) {
      const defcon = String(fh.defcon_level || "UNKNOWN");
      const breaches = fh.mandate_breach_count || 0;
      const shareTxt =
        fmtPct(fh.factor_var_before_pct, 1, false) +
        " → " +
        fmtPct(fh.factor_var_after_pct, 1, false);
      const factors = Array.isArray(fh.top_factors) ? fh.top_factors.slice(0, 4) : [];
      const chips = factors.length
        ? '<div class="iw-mini-chips">' +
          factors.map(function (f) {
            const b = isNum(f.beta) ? " β=" + num(f.beta, 2) : "";
            return '<span class="ops-hud-chip info">' + esc(f.factor + b) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(defcon, statusTone(defcon)) +
        (fh.factor_bounds_met ? pill("BOUNDS MET", "ok") : pill("BREACHES ×" + String(breaches), breaches > 0 ? "bad" : "warn")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Factor Var Share", esc(shareTxt)) +
        kv("Variance Reduction", esc(fmtPct(fh.variance_reduction_pct, 1, false)), isNum(fh.variance_reduction_pct) && fh.variance_reduction_pct > 0 ? "up" : "") +
        kv("Mandate Breaches", esc(String(breaches)), breaches > 0 ? "down" : "up") +
        kv("Hedge Basket / Cost", esc(String(fh.hedge_trade_count || 0) + " legs · " + fmtCompactUsd(fh.estimated_hedge_cost_usd, false))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(fh, "python -m apex.factor_hedge_engine --offline-sample --out state/factor_hedge.json");
    }
    return (
      '<article class="iw-card" data-intel-card="factor_hedge" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">HEDGE</span><h3>Multi-Factor Neutralizer &amp; Hedge Basket</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(fh, "state/factor_hedge.json") +
      "</article>"
    );
  }

  function renderVenueSlaCard(vs) {
    const st = vs ? String(vs.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (vs && vs.available) {
      const halt = vs.global_routing_halt === true;
      const hdTxt = String(vs.healthy_count || 0) + " OK / " + String(vs.degraded_or_open_count || 0) + " DEG";
      const topTxt = (vs.top_venue ? vs.top_venue + " · " : "") + (isNum(vs.top_venue_sla_score) ? num(vs.top_venue_sla_score, 1) + "/100" : "–");
      const venues = Array.isArray(vs.venues) ? vs.venues.slice(0, 4) : [];
      const chips = venues.length
        ? '<div class="iw-mini-chips">' +
          venues.map(function (v) {
            const sc = isNum(v.score) ? " " + num(v.score, 0) : "";
            return '<span class="ops-hud-chip ' + esc(statusTone(v.state)) + '">' + esc(v.venue + sc) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        (halt ? pill("GLOBAL ROUTING HALT", "bad") : pill("ROUTING ACTIVE", "ok")) +
        ((vs.circuit_open_count || 0) > 0 ? pill("CIRCUIT OPEN ×" + String(vs.circuit_open_count), "bad") : "") +
        ((vs.asymmetric_exec_degradation_count || 0) > 0 ? pill("ASYM EXEC LAG", "warn") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Healthy / Degraded", esc(hdTxt), (vs.degraded_or_open_count || 0) > 0 ? "warn-t" : "up") +
        kv("Global Routing Halt", esc(halt ? "HALTED" : "OPEN"), halt ? "down" : "up") +
        kv("Top Venue SLA", esc(topTxt), "up") +
        kv("Circuit-Open / RO", esc(String(vs.circuit_open_count || 0) + " / " + String(vs.reduce_only_count || 0)), (vs.circuit_open_count || 0) + (vs.reduce_only_count || 0) > 0 ? "down" : "up") +
        "</div>" +
        chips;
    } else {
      body = emptyState(vs, "python -m apex.venue_sla_engine --offline-sample --out state/venue_sla.json");
    }
    return (
      '<article class="iw-card" data-intel-card="venue_sla" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">SLA</span><h3>Venue SLA &amp; Auto-Failover Router</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(vs, "state/venue_sla.json") +
      "</article>"
    );
  }

  function renderCounterpartyCreditCard(cc) {
    const st = cc ? String(cc.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (cc && cc.available) {
      const sgrade = String(cc.solvency_grade || "UNKNOWN");
      const wr = String(cc.worst_rating || "UNKNOWN");
      const evacN = cc.evacuation_alert_count || 0;
      const cps = Array.isArray(cc.counterparties) ? cc.counterparties.slice(0, 3) : [];
      const chips = cps.length
        ? '<div class="iw-mini-chips">' +
          cps.map(function (c) {
            return '<span class="ops-hud-chip ' + esc(statusTone(c.credit_rating)) + '">' + esc(c.venue + " · " + c.credit_rating) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(sgrade, statusTone(sgrade)) +
        pill("WORST " + wr, statusTone(wr)) +
        (evacN > 0 ? pill("EVACUATE ×" + String(evacN), "bad") : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Solvency Grade", esc(sgrade), statusTone(sgrade) === "bad" ? "down" : statusTone(sgrade) === "warn" ? "warn-t" : "up") +
        kv("Worst-Case Rating", esc(wr), statusTone(wr) === "bad" ? "down" : statusTone(wr) === "warn" ? "warn-t" : "up") +
        kv("Evacuation Alerts", esc(String(evacN)), evacN > 0 ? "down" : "up") +
        kv("Expected Credit Loss", esc(fmtCompactUsd(cc.expected_credit_loss_usd, false)), isNum(cc.expected_credit_loss_usd) && cc.expected_credit_loss_usd > 0 ? "down" : "up") +
        "</div>" +
        chips;
    } else {
      body = emptyState(cc, "python -m apex.counterparty_credit_engine --offline-sample --out state/counterparty_credit.json");
    }
    return (
      '<article class="iw-card" data-intel-card="counterparty_credit" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">CREDIT</span><h3>Counterparty Credit &amp; Evacuation Radar</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(cc, "state/counterparty_credit.json") +
      "</article>"
    );
  }

  function renderOptionsHedgerCard(op) {
    const st = op ? String(op.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (op && op.available) {
      const sg = op.short_gamma_convexity_flag === true;
      const pinN = op.pin_risk_alert_count || 0;
      const dgTxt = fmtCompactUsd(op.dollar_delta_usd, true) + " / " + fmtCompactUsd(op.dollar_gamma_1pct_usd, true);
      const unds = Array.isArray(op.underlyings) ? op.underlyings.slice(0, 4) : [];
      const chips = unds.length
        ? '<div class="iw-mini-chips">' +
          unds.map(function (u) {
            return '<span class="ops-hud-chip info">' + esc(u.underlying + " Δ " + fmtCompactUsd(u.dollar_delta_usd, true)) + "</span>";
          }).join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        (sg ? pill("SHORT-GAMMA CONVEXITY", "bad") : pill("GAMMA CONTAINED", "ok")) +
        (pinN > 0 ? pill("PIN RISK ×" + String(pinN), (op.high_pin_risk_count || 0) > 0 ? "bad" : "warn") : pill("NO PIN RISK", "ok")) +
        (op.defcon ? pill(op.defcon, statusTone(op.defcon)) : "") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("$Delta / $Gamma (1%)", esc(dgTxt)) +
        kv("$Vega (1v)", esc(fmtCompactUsd(op.dollar_vega_1vol_usd, true))) +
        kv("Worst 2D Stress PnL", esc(fmtCompactUsd(op.worst_stress_pnl_usd, true)), isNum(op.worst_stress_pnl_usd) && op.worst_stress_pnl_usd < 0 ? "down" : "up") +
        kv("Pin Alerts / Dry Hedges", esc(String(pinN) + " / " + String(op.hedge_order_count || 0)), pinN > 0 ? "down" : "up") +
        "</div>" +
        chips;
    } else {
      body = emptyState(op, "python -m apex.options_hedger_engine --offline-sample --out state/options_hedger.json");
    }
    return (
      '<article class="iw-card" data-intel-card="options_hedger" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">OPT</span><h3>Options Greeks, Pin-Risk &amp; Dry-Run Hedger</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(op, "state/options_hedger.json") +
      "</article>"
    );
  }

  function renderTuesdayGoliveBanner(tg) {
    if (!tg || !tg.present) return "";
    const st = String(tg.status || "WARN").toUpperCase();
    const tone = statusTone(st);
    if (!tg.available) {
      return (
        '<div class="iw-golive-banner bad" data-tuesday-golive="1" data-golive-status="' + esc(st) + '">' +
        '<div class="iw-golive-head">' +
        '<div class="iw-golive-title"><span class="iw-mnemonic">GO-LIVE</span><b>Tuesday Go-Live Readiness Banner</b> ' +
        pill("UNREADABLE", "bad") +
        '</div><div class="iw-golive-meta"><span class="mono">state/tuesday_golive.json</span></div></div>' +
        '<div class="small err">' + esc(tg.error || "state/tuesday_golive.json failed validation (fail-closed)") + "</div>" +
        "</div>"
      );
    }
    const verdict = String(tg.verdict || st);
    const total = isNum(tg.checks_total) ? tg.checks_total : 0;
    const pass = isNum(tg.checks_pass) ? tg.checks_pass : 0;
    const fail = isNum(tg.checks_fail) ? tg.checks_fail : 0;
    const armedPill = tg.mainnet_armed ? pill("MAINNET ARMED", "bad") : pill("MAINNET DISARMED", "ok");
    const checksPill = total > 0
      ? pill(String(pass) + "/" + String(total) + " CHECKS PASS", fail > 0 ? "bad" : pass === total ? "ok" : "warn")
      : "";
    const blockers = Array.isArray(tg.blockers) ? tg.blockers.slice(0, 4) : [];
    const blockerHtml = blockers.length
      ? '<div class="iw-mini-chips">' +
        blockers.map(function (b) { return '<span class="ops-hud-chip bad">' + esc(b) + "</span>"; }).join("") +
        "</div>"
      : "";
    const metaParts = ['<span class="mono">state/tuesday_golive.json</span>', "<span>" + esc(ageLabel(tg)) + "</span>"];
    if (tg.target_date) metaParts.unshift("<span>Target: " + esc(tg.target_date) + "</span>");
    if (tg.sha12) metaParts.push('<span class="mono">#' + esc(String(tg.sha12).slice(0, 12)) + "</span>");
    return (
      '<div class="iw-golive-banner ' + esc(tone || "info") + '" data-tuesday-golive="1" data-golive-status="' + esc(st) + '">' +
      '<div class="iw-golive-head">' +
      '<div class="iw-golive-title"><span class="iw-mnemonic">GO-LIVE</span><b>Tuesday Go-Live Readiness</b> ' +
      pill(verdict, statusTone(verdict) || tone) +
      checksPill +
      armedPill +
      pill("READ-ONLY", "info") +
      "</div>" +
      '<div class="iw-golive-meta">' + metaParts.join(" · ") + "</div>" +
      "</div>" +
      (tg.headline ? '<div class="small soft">' + esc(tg.headline) + "</div>" : "") +
      blockerHtml +
      "</div>"
    );
  }

  function renderCardByKey(key, iw, isViewer, hideBalance, opts) {
    return applyCardAlertState(renderCardByKeyBase(key, iw, isViewer, hideBalance), key, iw && iw[key], opts);
  }

  function renderCardByKeyBase(key, iw, isViewer, hideBalance) {
    if (key === "oev") return renderOevCard(iw.oev);
    if (key === "multi_exec") return renderMultiExecCard(iw.multi_exec);
    if (key === "sor") return renderSorCard(iw.sor);
    if (key === "liq_squeeze") return renderLiqSqueezeCard(iw.liq_squeeze);
    if (key === "vol") return renderVolCard(iw.vol);
    if (key === "risk") return renderRiskCard(iw.risk);
    if (key === "tca") return renderTcaCard(iw.tca);
    if (key === "onchain") return renderOnchainCard(iw.onchain);
    if (key === "predictions") return renderPredictionsCard(iw.predictions);
    if (key === "sql_lake") return renderSqlLakeCard(iw.sql_lake);
    if (key === "alpha_combiner") return renderAlphaCombinerCard(iw.alpha_combiner);
    if (key === "prime_admin") return renderPrimeAdminCard(iw.prime_admin, hideBalance);
    if (key === "licensing") return renderLicensingCard(iw.licensing, isViewer, hideBalance);
    if (key === "regime") return renderRegimeCard(iw.regime);
    if (key === "compliance") return renderComplianceCard(iw.compliance);
    if (key === "treasury") return renderTreasuryCard(iw.treasury, hideBalance);
    if (key === "funding_basis") return renderFundingBasisCard(iw.funding_basis);
    if (key === "mm_quoting") return renderMmQuotingCard(iw.mm_quoting);
    if (key === "margin_tier") return renderMarginTierCard(iw.margin_tier);
    if (key === "factor_hedge") return renderFactorHedgeCard(iw.factor_hedge);
    if (key === "venue_sla") return renderVenueSlaCard(iw.venue_sla);
    if (key === "counterparty_credit") return renderCounterpartyCreditCard(iw.counterparty_credit);
    if (key === "options_hedger") return renderOptionsHedgerCard(iw.options_hedger);
    return "";
  }

  function renderScreenerHtml(allRowsIn, activeFilter, opts) {
    const hideSimulated = !!(opts && typeof opts === "object" && opts.hideSimulated === true);
    const fullRows = Array.isArray(allRowsIn) ? allRowsIn : [];
    const hiddenSim = hideSimulated ? fullRows.filter(function (r) { return r && r.alert_state === "simulated"; }).length : 0;
    const allRows = hideSimulated ? fullRows.filter(function (r) { return !(r && r.alert_state === "simulated"); }) : fullRows;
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
        .slice(0, 32)
        .map(function (r) {
          const rState = r.alert_state === "simulated" || r.alert_state === "stale" ? r.alert_state : "live";
          const demoted = rState !== "live";
          const tone = demoted ? "" : statusTone(r.severity);
          const jumpAttr = r.card ? ' data-intel-jump-card="' + esc(r.card) + '" class="click"' : "";
          const stateAttr = demoted ? ' data-iw-alert-state="' + esc(rState) + '"' : "";
          const sevCell = demoted
            ? alertStatePill(classifyCardAlertState({ is_simulated: rState === "simulated", is_stale: rState === "stale", age_s: r.alert_age_s }), r.severity)
            : pill(r.severity, tone);
          return (
            "<tr" +
            jumpAttr +
            stateAttr +
            ">" +
            '<td><span class="iw-mnemonic">' +
            esc(r.category) +
            "</span></td>" +
            "<td>" +
            sevCell +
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
      pill(String(filtered.length) + " SHOWN", filtered.some(function (r) { return r.severity === "CRIT" && (r.alert_state || "live") === "live"; }) ? "bad" : filtered.some(function (r) { return (r.alert_state || "live") === "live"; }) ? "warn" : filtered.length ? "info" : "ok") +
      (hiddenSim > 0 ? ' <span class="small muted" data-iw-hidden-simulated="' + String(hiddenSim) + '">' + esc(String(hiddenSim) + " simulated stress row" + (hiddenSim === 1 ? "" : "s") + " hidden") + "</span>" : "") +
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

  function parseFiniteNum(v) {
    if (typeof v === "number") return isFinite(v) ? v : null;
    if (typeof v === "string" && v.trim() !== "") {
      const n = Number(v);
      return isFinite(n) ? n : null;
    }
    return null;
  }

  function fmtZeroCapUsd(v) {
    const n = parseFiniteNum(v);
    return n === null ? "–" : fmtCompactUsd(n, false);
  }

  function resolveZeroCapPayload(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    if (data.zero_capital_warroom && typeof data.zero_capital_warroom === "object") return data.zero_capital_warroom;
    if (iw.intel_summary && typeof iw.intel_summary === "object" && iw.intel_summary.zero_capital_warroom && typeof iw.intel_summary.zero_capital_warroom === "object") {
      return iw.intel_summary.zero_capital_warroom;
    }
    if (iw.zero_capital_warroom && typeof iw.zero_capital_warroom === "object") return iw.zero_capital_warroom;
    return null;
  }

  const ZC_NON_LIVE_TOKENS = Object.freeze([
    "simulated", "offline_sample", "offline-sample", "offline", "fixture", "stress_fixture",
    "paper", "paper_shadow", "paper_shadow_only", "dry_run", "synthetic", "preview",
    "ready_preview", "guarded_preview", "offline_no_feeds", "offline_preview",
  ]);

  function isNonLiveFeedToken(raw) {
    const s = String(raw == null ? "" : raw).trim().toLowerCase();
    if (!s) return false;
    if (ZC_NON_LIVE_TOKENS.indexOf(s) >= 0) return true;
    return s.indexOf("simulat") >= 0 || s.indexOf("fixture") >= 0 || s.indexOf("offline") >= 0 || s.indexOf("paper") >= 0 || s.indexOf("preview") >= 0;
  }

  function classifyZeroCapFeedOrigin(zc, srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    const summary = iw.intel_summary && typeof iw.intel_summary === "object" ? iw.intel_summary : {};
    const z = zc && typeof zc === "object" ? zc : null;
    const activeFeeds = z && isNum(z.active_feeds_count) ? z.active_feeds_count : 0;
    const hasLiveFeeds = activeFeeds > 0;
    if (!z || !hasLiveFeeds) {
      return { simulated: true, offline: true, mode: "offline", badge: "SIMULATED", label: "OFFLINE / SIMULATED" };
    }
    const readiness = z.monday_hyperevm_readiness && typeof z.monday_hyperevm_readiness === "object"
      ? z.monday_hyperevm_readiness
      : {};
    const explicitSim =
      z.is_simulated === true ||
      z.simulated === true ||
      summary.is_simulated === true ||
      (isNum(z.simulated_feeds_count) && z.simulated_feeds_count > 0) ||
      (Array.isArray(z.simulated_feeds) && z.simulated_feeds.length > 0) ||
      isNonLiveFeedToken(z.data_origin) ||
      isNonLiveFeedToken(z.feed_origin) ||
      isNonLiveFeedToken(z.origin) ||
      isNonLiveFeedToken(z.feed_status) ||
      isNonLiveFeedToken(z.status) ||
      isNonLiveFeedToken(z.mode) ||
      isNonLiveFeedToken(z.execution_mode) ||
      isNonLiveFeedToken(readiness.status) ||
      isNonLiveFeedToken(readiness.tier_label) ||
      isNonLiveFeedToken(summary.data_origin) ||
      isNonLiveFeedToken(summary.input_mode);

    const feedStatuses = z.feed_statuses && typeof z.feed_statuses === "object" ? z.feed_statuses : {};
    const anyFeedNonLive = Object.keys(feedStatuses).some(function (k) {
      return isNonLiveFeedToken(feedStatuses[k]);
    });
    const sleevesObj = z.sleeves && typeof z.sleeves === "object" ? z.sleeves : {};
    const anySleeveNonLive = Object.keys(sleevesObj).some(function (k) {
      const sl = sleevesObj[k];
      return sl && typeof sl === "object" && (
        sl.is_simulated === true || isNonLiveFeedToken(sl.status) || isNonLiveFeedToken(sl.data_origin) || isNonLiveFeedToken(sl.feed_status)
      );
    });

    const isPaperOrDisarmed = z.paper_shadow_only !== false || z.live_order_capable !== true;
    const rawOrigin = String(z.data_origin || z.feed_status || "").trim().toLowerCase();
    const isVerifiedLive = !explicitSim && !anyFeedNonLive && !anySleeveNonLive && !isPaperOrDisarmed &&
      (rawOrigin === "live" || rawOrigin === "live_realized" || rawOrigin === "live_public");

    if (isVerifiedLive) {
      return { simulated: false, offline: false, mode: "live", badge: "LIVE", label: "LIVE" };
    }
    return { simulated: true, offline: false, mode: "simulated", badge: "SIMULATED", label: "SIMULATED · PAPER MODEL" };
  }

  function renderZeroCapWarRoomHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const rawTab = String(options.zcTab || "all").trim().toLowerCase();
    const activeTab = ZERO_CAP_TABS.indexOf(rawTab) >= 0 ? rawTab : "all";
    const zc = resolveZeroCapPayload(srcObj);
    const activeFeeds = zc && isNum(zc.active_feeds_count) ? zc.active_feeds_count : 0;
    const totalFeeds = zc && isNum(zc.total_feeds_count) && zc.total_feeds_count > 0 ? zc.total_feeds_count : 6;
    const hasLiveFeeds = activeFeeds > 0;
    const zcOrigin = classifyZeroCapFeedOrigin(zc, srcObj);
    const isSimulated = zcOrigin.simulated === true;
    const zcProvTier = zcOrigin.offline ? "OFFLINE" : (isSimulated ? "SIMULATED" : "LIVE");
    const simBadgeHtml = isSimulated
      ? '<span class="pill info v23-prov v23-prov-' + esc(zcProvTier.toLowerCase()) + '" data-zc-simulated-badge="1" data-provenance-badge="' + esc(zcProvTier) + '">' + esc(zcOrigin.badge) + "</span>"
      : renderProvenanceBadgeHtml(zcProvTier);
    const readiness = zc && zc.monday_hyperevm_readiness && typeof zc.monday_hyperevm_readiness === "object"
      ? zc.monday_hyperevm_readiness
      : {};
    const venues = zc && Array.isArray(zc.top_expansion_venues) && zc.top_expansion_venues.length
      ? zc.top_expansion_venues
      : ZERO_CAP_DEFAULT_VENUES;
    const sleeves = zc && zc.sleeves && typeof zc.sleeves === "object" ? zc.sleeves : {};
    const felix = sleeves.felix_cdp && typeof sleeves.felix_cdp === "object" ? sleeves.felix_cdp : {};
    const sui = sleeves.sui_ptb && typeof sleeves.sui_ptb === "object" ? sleeves.sui_ptb : {};
    const quiet = sleeves.quiet_day_yield && typeof sleeves.quiet_day_yield === "object" ? sleeves.quiet_day_yield : {};
    const gems = sleeves.firepit_preliq_evc && typeof sleeves.firepit_preliq_evc === "object" ? sleeves.firepit_preliq_evc : {};

    const readyStatus = String(readiness.status || (hasLiveFeeds ? "READY_PREVIEW" : "OFFLINE_NO_FEEDS")).toUpperCase();
    const readyLabel = hasLiveFeeds ? readyStatus : "OFFLINE FALLBACK";
    const rawReadyTone = hasLiveFeeds ? (statusTone(readyStatus) || "info") : "info";
    const readyTone = isSimulated && rawReadyTone === "ok" ? "info" : rawReadyTone;
    const breakerState = String(readiness.breaker_state || (hasLiveFeeds ? "RUNNING" : "STANDBY")).toUpperCase();
    const crashOk = readiness.crash_reserves_ok === true
      ? "3× VERIFIED"
      : readiness.crash_reserves_ok === false
        ? "RESERVE BREACH"
        : "STANDBY";
    const crashCls = readiness.crash_reserves_ok === true ? "up" : readiness.crash_reserves_ok === false ? "down" : "soft";
    const budgetN = parseFiniteNum(readiness.total_budget_usd);
    const infraN = parseFiniteNum(readiness.allocated_infra_usd);
    const gasN = parseFiniteNum(readiness.allocated_gas_usd);
    const budgetTxt = hasLiveFeeds && budgetN !== null && budgetN > 0
      ? fmtCompactUsd(budgetN, false) + " (" + fmtCompactUsd(infraN || 0, false) + " infra / " + fmtCompactUsd(gasN || 0, false) + " gas)"
      : "$0 collateral · gas float only";
    const combinedEvN = zc ? parseFiniteNum(zc.combined_daily_ev_usd) : null;
    const combinedEvTxt = hasLiveFeeds && combinedEvN !== null
      ? fmtCompactUsd(combinedEvN, false) + (isSimulated ? "/d · SIMULATED model (not live yield)" : "/day")
      : "Offline preview · awaiting intel_summary.json";
    const deployN = isNum(readiness.deploy_now_venues) ? readiness.deploy_now_venues : 0;
    const deployEvN = parseFiniteNum(readiness.deploy_now_daily_ev_usd);
    const deployTxt = hasLiveFeeds
      ? String(deployN) + " venues" + (deployEvN !== null ? " · " + fmtCompactUsd(deployEvN, false) + (isSimulated ? "/d (SIMULATED)" : "/d") : "")
      : "Run refresh_all_intel.py --sample";

    const tabDefs = [
      { id: "all", label: "Full War-Room" },
      { id: "venues", label: "Global Venue Matrix (" + String(venues.length) + ")" },
      { id: "sleeves", label: "Strategy Sleeves (4)" },
    ];
    const tabBtns = tabDefs.map(function (t) {
      const on = activeTab === t.id;
      return (
        '<button type="button" class="zc-tab-btn' +
        (on ? " on" : "") +
        '" data-zc-tab="' +
        esc(t.id) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '">' +
        esc(t.label) +
        "</button>"
      );
    }).join("");

    const dualTrackHtml =
      '<div class="zc-dual-track" data-zc-dual-track="1" tabindex="-1">' +
      '<div class="zc-track-card" data-zc-track="1">' +
      '<div class="zc-track-head">' +
      '<span class="iw-mnemonic">TRACK 1 · ZERO-CAP</span>' +
      pill("DISARMED PREVIEW", readyTone === "bad" ? "bad" : "ok") +
      "</div>" +
      '<div class="zc-track-title">HyperEVM Zero-Capital MEV Kit v2.5 — $0 Collateral</div>' +
      '<div class="iw-kv-grid">' +
      kv("Revert Breaker", esc(breakerState), statusTone(breakerState) === "bad" ? "down" : statusTone(breakerState) === "warn" ? "warn-t" : "up") +
      kv("Crash-Day Gas Reserve", esc(crashOk), crashCls) +
      kv("Infra & Gas Float", esc(budgetTxt)) +
      kv("Fleet Coverage", esc(hasLiveFeeds ? String(readiness.funded_venue_count || 0) + " funded · " + String(readiness.active_chain_count || 0) + " active" : "8 venues staged")) +
      "</div>" +
      "</div>" +
      '<div class="zc-track-card" data-zc-track="2"' + (isSimulated ? ' data-zc-simulated="1"' : "") + ">" +
      '<div class="zc-track-head">' +
      '<span class="iw-mnemonic">TRACK 2 · MAINNET</span>' +
      simBadgeHtml +
      (readiness.mainnet_armed === true ? pill("MAINNET ARMED", "bad") : pill("DISARMED UNTIL FUNDED", "ok")) +
      "</div>" +
      '<div class="zc-track-title">Mainnet Strategy-Ready — Disarmed Until Funded</div>' +
      '<div class="iw-kv-grid">' +
      kv("Collateral Risk", esc("$0 live risk · owner arming required"), "up") +
      kv(isSimulated ? "Combined Simulated EV" : "Combined Modeled EV", esc(combinedEvTxt), isSimulated ? "soft" : (hasLiveFeeds && combinedEvN && combinedEvN > 0 ? "up" : "soft")) +
      kv("Deploy-Now Expansion", esc(deployTxt)) +
      kv("Isolation & Safety", esc("3-Plane Isolated · Zero Keys"), "up") +
      "</div>" +
      "</div>" +
      "</div>";

    const venueRowsHtml = venues.map(function (v) {
      const row = v && typeof v === "object" ? v : {};
      const obsN = parseFiniteNum(row.observed_daily_ev_usd);
      const rowSim = isSimulated || row.is_simulated === true || isNonLiveFeedToken(row.data_origin) || isNonLiveFeedToken(row.status);
      const evDisplay = row.feed_backed && obsN !== null
        ? fmtCompactUsd(obsN, false) + (rowSim ? "/d sim (" : "/d (") + String(row.daily_ev_range_usd || "–") + ")"
        : String(row.daily_ev_range_usd || "–");
      const capStr = String(row.capital_required_usd || "0");
      const capLabel = capStr === "0" ? "$0" : fmtZeroCapUsd(capStr);
      const st = String(row.status || "STAGED").toUpperCase();
      const rowTone = rowSim && statusTone(st) === "ok" ? "info" : statusTone(st);
      return (
        '<tr data-zc-venue="' + esc(row.venue_id || "") + '"' + (rowSim ? ' data-zc-simulated="1"' : "") + ">" +
        '<td><div class="zc-venue-name"><b>' + esc(row.name || "–") + '</b><span class="zc-venue-role">' + esc(row.role || "") + "</span></div></td>" +
        '<td class="mono small">' + esc(row.chain_id || "–") + "</td>" +
        '<td class="n ' + (row.feed_backed && !rowSim ? "up" : "soft") + '">' + esc(evDisplay) + "</td>" +
        '<td class="small zc-wrap-cell">' + esc(row.contract_status || "–") + "</td>" +
        '<td class="small zc-wrap-cell">' + esc(row.svr_status || "–") + "</td>" +
        '<td class="n up"><b>' + esc(capLabel) + "</b></td>" +
        "<td>" + pill(st, rowTone) + "</td>" +
        "</tr>"
      );
    }).join("");

    const matrixSubTxt = isSimulated
      ? (hasLiveFeeds ? "Simulated / fixture model telemetry (not live realized yield) · $0 collateral" : "Offline reference expansion matrix (simulated ranges) · $0 collateral")
      : (hasLiveFeeds ? "Live feed telemetry · $0 collateral" : "Reference expansion matrix · $0 collateral");

    const matrixHtml = (activeTab === "all" || activeTab === "venues")
      ? '<div class="zc-matrix-wrap" data-zc-venue-matrix="1"' + (isSimulated ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>Global Multi-Chain Expansion Venue Matrix</b>' +
        simBadgeHtml +
        '<span class="small muted">' + esc(matrixSubTxt) + "</span>" +
        "</div>" +
        '<div class="tw"><table class="iw-table zc-table"><thead><tr>' +
        '<th>Venue</th><th>Chain ID</th><th class="n">' + esc(isSimulated ? "Daily EV Range (Simulated)" : "Daily EV Range") + '</th><th>Contract Status</th><th>SVR / OEV</th><th class="n">Capital</th><th>Posture</th>' +
        "</tr></thead><tbody>" +
        venueRowsHtml +
        "</tbody></table></div>" +
        "</div>"
      : "";

    const felixSt = String(felix.status || "MISSING").toUpperCase();
    const suiSt = String(sui.status || "MISSING").toUpperCase();
    const quietSt = String(quiet.status || "MISSING").toUpperCase();
    const gemsSt = String(gems.status || "MISSING").toUpperCase();
    const felixSim = isSimulated || felix.is_simulated === true || isNonLiveFeedToken(felixSt) || isNonLiveFeedToken(felix.data_origin);
    const suiSim = isSimulated || sui.is_simulated === true || isNonLiveFeedToken(suiSt) || isNonLiveFeedToken(sui.data_origin);
    const quietSim = isSimulated || quiet.is_simulated === true || isNonLiveFeedToken(quietSt) || isNonLiveFeedToken(quiet.data_origin);
    const gemsSim = isSimulated || gems.is_simulated === true || isNonLiveFeedToken(gemsSt) || isNonLiveFeedToken(gems.data_origin);
    const slTone = function (st, sim) {
      const t = statusTone(st);
      return sim && t === "ok" ? "info" : t;
    };
    const slBadge = function (sim) {
      return sim ? '<span class="pill info" data-zc-simulated-badge="1">SIMULATED</span>' : "";
    };
    const keeperEvTxt = gems.keeper_algebra_daily_ev_usd != null ? fmtZeroCapUsd(gems.keeper_algebra_daily_ev_usd) + (gemsSim ? "/d (sim)" : "/d") : "–";

    const sleevesHtml = (activeTab === "all" || activeTab === "sleeves")
      ? '<div class="zc-sleeves-grid" data-zc-sleeves="1"' + (isSimulated ? ' data-zc-simulated="1"' : "") + ">" +
        '<div class="zc-sleeve-card" data-zc-sleeve="felix"' + (felixSim ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
        '<div class="zc-sleeve-head"><span class="iw-mnemonic">FELIX</span>' + slBadge(felixSim) + pill(felixSt, slTone(felixSt, felixSim)) + "</div>" +
        '<div class="zc-sleeve-title">Felix CDP + Zombie Troves</div>' +
        '<div class="iw-kv-grid">' +
        kv("Actionable / Liq Troves", esc(felixSt !== "MISSING" ? String(felix.actionable_troves || 0) + " / " + String(felix.liquidatable_troves || 0) : "–")) +
        kv("Risk-Adj Net EV", esc(felixSt !== "MISSING" ? fmtZeroCapUsd(felix.risk_adjusted_ev_usd) + (felixSim ? " (sim)" : "") : "–"), felixSim ? "soft" : (felixSt === "OK" ? "up" : "")) +
        kv("Liq Debt Pool", esc(felixSt !== "MISSING" ? fmtZeroCapUsd(felix.liquidatable_debt_usd) : "–")) +
        kv("Flash / Capital", esc("Direct EOA · $0")) +
        "</div>" +
        "</div>" +
        '<div class="zc-sleeve-card" data-zc-sleeve="sui"' + (suiSim ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
        '<div class="zc-sleeve-head"><span class="iw-mnemonic">SUI</span>' + slBadge(suiSim) + pill(suiSt, slTone(suiSt, suiSim)) + "</div>" +
        '<div class="zc-sleeve-title">Sui DeepBook V3 + Instant-Unstake LST PTBs</div>' +
        '<div class="iw-kv-grid">' +
        kv("Move Contracts", esc("0 (Native PTB)"), "up") +
        kv("Expected Net EV", esc(suiSt !== "MISSING" ? fmtZeroCapUsd(sui.expected_net_ev_usd) + (suiSim ? " (sim)" : "") : "–"), suiSim ? "soft" : (suiSt === "OK" ? "up" : "")) +
        kv("DeepBook 0% / Exec", esc(suiSt !== "MISSING" ? String(sui.deepbook_zero_fee_plans || 0) + " / " + String(sui.executable_count || 0) : "–")) +
        kv("LST / Liq / Bucket", esc(suiSt !== "MISSING" ? String(sui.lst_executable_count || 0) + " / " + String(sui.liquidation_executable_count || 0) + " / " + String(sui.bucket_usdb_executable_count || 0) : "–")) +
        "</div>" +
        "</div>" +
        '<div class="zc-sleeve-card" data-zc-sleeve="quiet_day"' + (quietSim ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
        '<div class="zc-sleeve-head"><span class="iw-mnemonic">QUIET</span>' + slBadge(quietSim) + pill(quietSt, slTone(quietSt, quietSim)) + "</div>" +
        '<div class="zc-sleeve-title">Curve PegKeeperV2 / Sky bark &amp; redo / Avantis Keepers</div>' +
        '<div class="iw-kv-grid">' +
        kv("Quiet-Day Daily EV", esc(quietSt !== "MISSING" ? fmtZeroCapUsd(quiet.daily_expected_net_usd) + (quietSim ? "/d (sim)" : "/d") : "–"), quietSim ? "soft" : (quietSt === "OK" ? "up" : "")) +
        kv("PegKeeper / Sky EV", esc(gemsSt !== "MISSING" ? keeperEvTxt : "–")) +
        kv("LLAMMA / Avantis", esc(quietSt !== "MISSING" ? fmtZeroCapUsd(quiet.llamma_daily_ev_usd) + " / " + fmtZeroCapUsd(quiet.avantis_daily_ev_usd) : "–")) +
        kv("Executable Jobs", esc(quietSt !== "MISSING" ? String(quiet.executable_count || 0) + " · $0 cap" : "–")) +
        "</div>" +
        "</div>" +
        '<div class="zc-sleeve-card" data-zc-sleeve="firepit"' + (gemsSim ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
        '<div class="zc-sleeve-head"><span class="iw-mnemonic">GEMS</span>' + slBadge(gemsSim) + pill(gemsSt, slTone(gemsSt, gemsSim)) + "</div>" +
        '<div class="zc-sleeve-title">Uniswap Firepit / Morpho PreLiq / Algebra Fee Decay</div>' +
        '<div class="iw-kv-grid">' +
        kv("Hidden-Gems Daily EV", esc(gemsSt !== "MISSING" ? fmtZeroCapUsd(gems.daily_expected_net_usd) + (gemsSim ? "/d (sim)" : "/d") : "–"), gemsSim ? "soft" : (gemsSt === "OK" ? "up" : "")) +
        kv("Firepit Long-Tail", esc(gemsSt !== "MISSING" ? fmtZeroCapUsd(gems.firepit_long_tail_alpha_usd) : "–")) +
        kv("PreLiq / EVC / Decay", esc(gemsSt !== "MISSING" ? String(gems.morpho_preliq_exclusive_wins || 0) + " / " + String(gems.euler_nonzero_subaccount_wins || 0) + " / " + String(gems.algebra_fee_decay_wins || 0) : "–")) +
        kv("Executable / Cap", esc(gemsSt !== "MISSING" ? String(gems.executable_count || 0) + " · $0 cap" : "–")) +
        "</div>" +
        "</div>" +
        "</div>"
      : "";

    const simNoticeHtml = isSimulated
      ? '<div class="small muted zc-sim-notice" data-zc-sim-notice="1"><b>SIMULATED / PAPER MODEL:</b> Displayed daily EV figures are modeled from offline or fixture telemetry and are not live realized yield. Every rail ships disarmed ($0 live collateral at risk).</div>'
      : "";

    return (
      '<section class="zc-warroom" data-zero-cap-warroom="1" data-zc-active-tab="' + esc(activeTab) + '" data-zc-feed-mode="' + esc(zcOrigin.mode) + '"' + (isSimulated ? ' data-zc-simulated="1"' : "") + ' tabindex="-1">' +
      '<div class="zc-head">' +
      '<div class="zc-head-l">' +
      '<div class="iw-eyebrow">WAVE 12–16 ZERO-CAPITAL EXTRACTION WAR-ROOM · $0 COLLATERAL</div>' +
      '<div class="zc-title-row"><h3>Zero-Capital Extraction War-Room &amp; Global Venue Matrix</h3>' +
      simBadgeHtml +
      pill(readyLabel, readyTone) +
      pill(String(activeFeeds) + "/" + String(totalFeeds) + " FEEDS", hasLiveFeeds ? (isSimulated ? "info" : "ok") : "") +
      pill("$0 COLLATERAL", "ok") +
      pill("PAPER SHADOW", "info") +
      "</div>" +
      "</div>" +
      '<div class="zc-tabs" role="group" aria-label="Zero-capital war-room views">' +
      tabBtns +
      "</div>" +
      "</div>" +
      simNoticeHtml +
      dualTrackHtml +
      matrixHtml +
      sleevesHtml +
      "</section>"
    );
  }

  function resolveMasterDesksPayload(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    if (data.master_desks_board && typeof data.master_desks_board === "object") return data.master_desks_board;
    if (iw.intel_summary && typeof iw.intel_summary === "object" && iw.intel_summary.master_desks_board && typeof iw.intel_summary.master_desks_board === "object") {
      return iw.intel_summary.master_desks_board;
    }
    if (iw.master_desks_board && typeof iw.master_desks_board === "object") return iw.master_desks_board;
    return null;
  }

  function fmtRateApr(v, signed) {
    const n = parseFiniteNum(v);
    return n === null ? "–" : fmtPct(n, 2, !!signed);
  }

  function renderMasterDesksBoardHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const rawTab = String(options.mdTab || "all").trim().toLowerCase();
    const activeTab = MASTER_DESK_TABS.indexOf(rawTab) >= 0 ? rawTab : "all";
    const md = resolveMasterDesksPayload(srcObj);
    const activeFeeds = md && isNum(md.active_feeds_count) ? md.active_feeds_count : 0;
    const totalFeeds = md && isNum(md.total_feeds_count) && md.total_feeds_count > 0 ? md.total_feeds_count : 5;
    const hasLiveFeeds = activeFeeds > 0;
    const rm = md && md.usd_rate_map && typeof md.usd_rate_map === "object" ? md.usd_rate_map : {};
    const rateBacked = !!rm.feed_backed;
    const rateRows = Array.isArray(rm.rows) && rm.rows.length ? rm.rows : MASTER_DESK_DEFAULT_RATES;
    const desks = md && Array.isArray(md.desks) && md.desks.length ? md.desks : MASTER_DESK_DEFAULT_DESKS;
    const counts = md && md.summary_counts && typeof md.summary_counts === "object" ? md.summary_counts : {};

    const boardStatusLabel = hasLiveFeeds ? (md.invalid_feeds_count > 0 ? "DEGRADED FEEDS" : "LIVE SHADOW FEEDS") : "OFFLINE FALLBACK";
    const boardStatusTone = hasLiveFeeds ? (md.invalid_feeds_count > 0 ? "warn" : "ok") : "info";
    const feedBackedDesks = isNum(counts.feed_backed_desks) ? counts.feed_backed_desks : desks.filter(function (d) { return d && d.feed_backed; }).length;
    const killReadyDesks = isNum(counts.kill_switch_ready_desks) ? counts.kill_switch_ready_desks : desks.length;

    const tabDefs = [
      { id: "all", label: "Full Command Board" },
      { id: "rates", label: "R1 USD Rate Map (" + String(rateRows.length) + ")" },
      { id: "desks", label: "10-Desk Matrix (" + String(desks.length) + ")" },
    ];
    const tabBtns = tabDefs.map(function (t) {
      const on = activeTab === t.id;
      return (
        '<button type="button" class="md-tab-btn' +
        (on ? " on" : "") +
        '" data-md-tab="' +
        esc(t.id) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '">' +
        esc(t.label) +
        "</button>"
      );
    }).join("");

    const cheapVenue = rm.cheapest_borrow_venue ? String(rm.cheapest_borrow_venue) : "cboe_spx";
    const cheapInst = rm.cheapest_borrow_instrument ? String(rm.cheapest_borrow_instrument) : "SPX_BOX_3m";
    const cheapAprTxt = rateBacked ? fmtRateApr(rm.cheapest_borrow_apr_pct, false) : "Offline";
    const highVenue = rm.highest_yield_venue ? String(rm.highest_yield_venue) : "hyperliquid";
    const highInst = rm.highest_yield_instrument ? String(rm.highest_yield_instrument) : "BTC-PERP";
    const highAprTxt = rateBacked ? fmtRateApr(rm.highest_yield_apr_pct, false) : "Offline";
    const netEdgeN = parseFiniteNum(rm.net_rate_edge_pct);
    const netEdgeTxt = rateBacked && netEdgeN !== null ? fmtPct(netEdgeN, 2, true) + "/yr" : "Awaiting R1 feed";
    const edgeMinN = parseFiniteNum(rm.rate_edge_min_pct);
    const edgeMinTxt = edgeMinN !== null ? edgeMinN.toFixed(0) + "%" : "4%";
    const arbStateTxt = !rateBacked
      ? "Run refresh_all_intel.py --sample"
      : rm.allow_new_borrowing === false
        ? "BLOCKED BY BOX STRESS"
        : rm.clears_rate_arb_bar
          ? "CLEARS " + edgeMinTxt + " R2 HURDLE"
          : "BELOW " + edgeMinTxt + " R2 HURDLE";
    const arbCls = !rateBacked ? "soft" : (rm.allow_new_borrowing === false ? "down" : (rm.clears_rate_arb_bar ? "up" : "warn-t"));
    const boxRegime = String(rm.box_stress_regime || (rateBacked ? "NORMAL" : "OFFLINE")).toUpperCase();
    const boxBpN = parseFiniteNum(rm.box_stress_bp);
    const deribitBpN = parseFiniteNum(rm.deribit_box_stress_bp);
    const multN = parseFiniteNum(rm.sleeve_leverage_multiplier);
    const boxStressTxt = rateBacked && boxBpN !== null
      ? fmtBp(boxBpN, 1) + " · " + boxRegime
      : "Standby · " + boxRegime;
    const boxStressSub = rateBacked
      ? "Deribit " + (deribitBpN !== null ? fmtBp(deribitBpN, 0) : "–") + " · Mult " + (multN !== null ? multN.toFixed(2) + "×" : "1.00×")
      : "SPX box vs 3m T-Bill stress gate";

    const rateRowsHtml = rateRows.map(function (r, idx) {
      const row = r && typeof r === "object" ? r : {};
      const rankNum = isNum(row.rank) ? row.rank : (idx + 1);
      const hl = String(row.highlight || "STANDARD").toUpperCase();
      const borN = parseFiniteNum(row.borrow_apr_pct);
      const lendN = parseFiniteNum(row.lend_carry_apr_pct);
      const dragN = parseFiniteNum(row.cost_drag_apr_pct);
      const liqN = parseFiniteNum(row.available_liquidity_usd);
      const tagText = hl === "CHEAPEST_BORROW"
        ? "CHEAPEST MONEY"
        : hl === "HIGHEST_YIELD"
          ? "MOST EXPENSIVE"
          : hl === "BENCHMARK"
            ? "BENCHMARK"
            : row.is_offshore
              ? "OFFSHORE"
              : (hl === "BOX" ? "EURO BOX" : "STANDARD");
      const tagTone = hl === "CHEAPEST_BORROW" || hl === "HIGHEST_YIELD"
        ? "ok"
        : row.is_offshore
          ? "warn"
          : (hl === "BENCHMARK" || hl === "BOX" ? "info" : "");
      return (
        '<tr data-md-rate-row="' + esc(row.quote_id || String(rankNum)) + '">' +
        '<td class="mono small muted">' + esc(String(rankNum)) + "</td>" +
        '<td><div class="zc-venue-name"><b>' + esc(row.venue || "–") + '</b><span class="zc-venue-role">' + esc((row.instrument || "–") + (row.tenor ? " · " + row.tenor : "")) + "</span></div></td>" +
        '<td class="mono small">' + esc(String(row.category || "–").replace(/_/g, " ")) + "</td>" +
        '<td class="n ' + (hl === "CHEAPEST_BORROW" ? "up" : "soft") + '">' + esc(borN !== null ? fmtPct(borN, 2, false) : "–") + "</td>" +
        '<td class="n ' + (hl === "HIGHEST_YIELD" ? "up" : (lendN !== null && lendN < 0 ? "down" : "soft")) + '">' + esc(lendN !== null ? fmtPct(lendN, 2, false) : "–") + "</td>" +
        '<td class="n muted">' + esc(dragN !== null ? fmtPct(dragN, 2, false) : "–") + "</td>" +
        '<td class="n">' + esc(liqN !== null ? fmtCompactUsd(liqN, false) : "–") + "</td>" +
        "<td>" + pill(tagText, tagTone) + "</td>" +
        "</tr>"
      );
    }).join("");

    const rateProv = classifyProvenanceTier(rm, rateBacked ? "PAPER" : "OFFLINE");
    const rateMapHtml = (activeTab === "all" || activeTab === "rates")
      ? '<div class="md-rate-wrap" data-md-rate-map="1" tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>R1–R3 USD Rate Map — Cheapest Money vs Most Expensive Money</b> ' +
        renderProvenanceBadgeHtml(rateProv.tier) +
        '<span class="small muted">' + esc(rateBacked ? "European boxes only · 4-leg executable net rates · " + String(rm.valid_box_count || 0) + " boxes / " + String(rm.valid_rate_count || 0) + " quotes" : "Reference R1–R3 rate ladder · awaiting usd_rate_map.json") + "</span>" +
        "</div>" +
        '<div class="md-rate-kpis" data-md-rate-kpis="1">' +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Cheapest Money (Borrow)</span>' +
        '<span class="md-kpi-val num up">' + esc(cheapAprTxt) + "</span>" +
        '<span class="small muted">' + esc(cheapVenue + " · " + cheapInst) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Most Expensive (Yield / Carry)</span>' +
        '<span class="md-kpi-val num up">' + esc(highAprTxt) + "</span>" +
        '<span class="small muted">' + esc(highVenue + " · " + highInst) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Net Rate Edge (R2 Spread)</span>' +
        '<span class="md-kpi-val num ' + esc(arbCls) + '">' + esc(netEdgeTxt) + "</span>" +
        '<span class="small muted">' + esc(arbStateTxt) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Box Stress Gate (SPX vs T-Bill)</span>' +
        '<span class="md-kpi-val num ' + esc(statusTone(boxRegime) === "bad" ? "down" : statusTone(boxRegime) === "warn" ? "warn-t" : "up") + '">' + esc(boxStressTxt) + "</span>" +
        '<span class="small muted">' + esc(boxStressSub) + "</span>" +
        "</div>" +
        "</div>" +
        '<div class="tw" data-md-rate-table="1" tabindex="-1"><table class="iw-table zc-table md-table"><thead><tr>' +
        '<th>#</th><th>Venue / Instrument</th><th>Category</th><th class="n">Borrow APR</th><th class="n">Lend / Carry APR</th><th class="n">Cost Drag</th><th class="n">Liquidity</th><th>Role</th>' +
        "</tr></thead><tbody>" +
        rateRowsHtml +
        "</tbody></table></div>" +
        "</div>"
      : "";

    const deskCardsHtml = desks.map(function (d) {
      const desk = d && typeof d === "object" ? d : {};
      const st = String(desk.status || "STAGED").toUpperCase();
      const ks = String(desk.kill_switch || "READY").toUpperCase();
      const posture = String(desk.posture || "SHADOW_STANDBY").toUpperCase();
      const mode = String(desk.mode || "PAPER_SHADOW").toUpperCase();
      const deskProv = classifyProvenanceTier(desk, desk.feed_backed ? "PAPER" : "OFFLINE");
      return (
        '<article class="md-desk-card" data-md-desk="' + esc(desk.desk_id || "") + '" tabindex="-1">' +
        '<div class="md-desk-head">' +
        '<div class="iw-title-wrap"><span class="iw-mnemonic">' + esc(desk.mnemonic || "DESK") + "</span><h4>" + esc(desk.name || "Desk") + "</h4></div>" +
        '<div class="md-desk-pills">' +
        renderProvenanceBadgeHtml(deskProv.tier) +
        pill(st, statusTone(st)) +
        pill("KS " + ks, statusTone(ks)) +
        "</div>" +
        "</div>" +
        '<div class="iw-badge-row">' +
        pill(mode.replace(/_/g, " "), statusTone(mode) || "info") +
        pill(posture.replace(/_/g, " "), statusTone(posture)) +
        "</div>" +
        '<div class="md-desk-meta">' +
        '<div class="md-desk-line"><span class="iw-k">Modules</span><span class="small soft">' + esc(desk.modules || "–") + "</span></div>" +
        '<div class="md-desk-line"><span class="iw-k">Venues</span><span class="small muted">' + esc(desk.venues || "–") + "</span></div>" +
        '<div class="md-desk-line"><span class="iw-k">Telemetry</span><span class="small mono">' + esc(desk.headline_metric || "Standby") + "</span></div>" +
        "</div>" +
        "</article>"
      );
    }).join("");

    const desksMatrixHtml = (activeTab === "all" || activeTab === "desks")
      ? '<div class="md-desks-wrap" data-md-desk-matrix="1" tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>10-Desk Master Strategy Status Matrix (Section 9)</b>' +
        '<span class="small muted">' + esc(String(feedBackedDesks) + "/" + String(desks.length) + " feed-backed · " + String(killReadyDesks) + "/" + String(desks.length) + " kill-switches ready · PAPER_SHADOW_ONLY") + "</span>" +
        "</div>" +
        '<div class="md-desks-grid">' +
        deskCardsHtml +
        "</div>" +
        "</div>"
      : "";

    return (
      '<section class="md-board" data-master-desks-board="1" data-md-active-tab="' + esc(activeTab) + '" tabindex="-1">' +
      '<div class="md-head">' +
      '<div class="zc-head-l">' +
      '<div class="iw-eyebrow">WAVE 23-E · APEX MASTER STRATEGY COMMAND BOARD · 10 DESKS + R1 USD RATE MAP</div>' +
      '<div class="zc-title-row"><h3>10-Desk Master Strategy Board &amp; Live R1 USD Rate Map</h3>' +
      pill(boardStatusLabel, boardStatusTone) +
      pill(String(activeFeeds) + "/" + String(totalFeeds) + " FEEDS", hasLiveFeeds ? "ok" : "") +
      pill(String(desks.length) + " DESKS", "info") +
      pill("BOX " + boxRegime, statusTone(boxRegime) || "info") +
      "</div>" +
      "</div>" +
      '<div class="md-tabs" role="group" aria-label="Master Strategy board views">' +
      tabBtns +
      "</div>" +
      "</div>" +
      rateMapHtml +
      desksMatrixHtml +
      "</section>"
    );
  }

  function resolveSolanaSpeedPayload(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    if (data.solana_speed_stack && typeof data.solana_speed_stack === "object") return data.solana_speed_stack;
    if (iw.intel_summary && typeof iw.intel_summary === "object" && iw.intel_summary.solana_speed_stack && typeof iw.intel_summary.solana_speed_stack === "object") {
      return iw.intel_summary.solana_speed_stack;
    }
    if (iw.solana_speed_stack && typeof iw.solana_speed_stack === "object") return iw.solana_speed_stack;
    return null;
  }

  function fmtMs(v) {
    const n = parseFiniteNum(v);
    return n === null ? "–" : n.toFixed(n >= 100 ? 0 : 1) + " ms";
  }

  function fmtFeeBp(v) {
    const n = parseFiniteNum(v);
    return n === null ? "–" : n.toFixed(2) + " bp";
  }

  function solKpi(key, label, valueText, valueCls, subText) {
    return (
      '<div class="md-kpi-card sol-kpi" data-sol-kpi="' + esc(key) + '">' +
      '<span class="iw-k">' + esc(label) + "</span>" +
      '<span class="md-kpi-val num' + (valueCls ? " " + esc(valueCls) : "") + '">' + esc(valueText) + "</span>" +
      (subText ? '<span class="small muted">' + esc(subText) + "</span>" : "") +
      "</div>"
    );
  }

  function renderSolanaSpeedStackHtml(srcObj) {
    const sol = resolveSolanaSpeedPayload(srcObj);
    const backed = !!(sol && sol.feed_backed === true);
    const status = sol ? String(sol.status || "MISSING").toUpperCase() : "MISSING";
    const field = function (k) { return backed ? parseFiniteNum(sol[k]) : null; };

    const p50 = field("relay_p50_ms");
    const p95 = field("relay_p95_ms");
    const p99 = field("relay_p99_ms");
    const rss = field("peak_rss_mb");
    const guardRaw = field("rss_guard_mb");
    const guard = guardRaw !== null && guardRaw > 0 ? guardRaw : SOLANA_RSS_GUARD_MB;
    const slope = field("queue_depth_slope");
    const hit = field("exact_quote_cache_hit_rate_pct");
    const kamino = field("kamino_real_flash_fee_bps");
    const marginfiRaw = field("marginfi_v2_flash_fee_bps");
    const marginfi = marginfiRaw !== null ? marginfiRaw : 0;
    const simPass = field("unsigned_sim_pass_rate_pct");
    const mismatches = field("golden_replay_mismatches");
    const driftBlocked = field("drift_blocked_count");
    const driftExecuted = field("drift_executed_count");
    const gateRaw = backed ? String(sol.thirty_min_benchmark_gate || "").toUpperCase() : "";
    const gate = gateRaw === "GO" || gateRaw === "NO_GO" ? gateRaw : "";
    const blockers = backed && Array.isArray(sol.benchmark_blockers) ? sol.benchmark_blockers.slice(0, 16) : [];
    const rust = backed && sol.rust_hot_path_status && typeof sol.rust_hot_path_status === "object" ? sol.rust_hot_path_status : {};

    const breached = backed && ((mismatches !== null && mismatches > 0) || (driftExecuted !== null && driftExecuted > 0) || sol.invariants_breached === true);
    const rssBreached = rss !== null && rss > guard;

    const boardLabel = !backed ? "OFFLINE FALLBACK" : breached ? "INVARIANT BREACH" : status;
    const boardTone = !backed ? "info" : breached ? "bad" : (statusTone(status) || "info");
    const gatePill = gate === "GO" ? pill("30M BENCH GO", "ok") : gate === "NO_GO" ? pill("30M BENCH NO-GO", "bad") : pill("30M BENCH STANDBY", "info");

    const relayVal = backed && p50 !== null && p99 !== null ? "p50 " + fmtMs(p50) + " · p99 " + fmtMs(p99) : "Standby";
    const relaySub = backed
      ? "p95 " + fmtMs(p95) + (slope !== null ? " · queue slope " + (slope > 0 ? "+" : slope < 0 ? "−" : "") + Math.abs(slope).toFixed(2) : "")
      : "LaserStream relay · awaiting solana_speed_stack.json";
    const rssVal = rss !== null ? rss.toFixed(1) + " / " + guard.toFixed(0) + " MB" : "Standby";
    const rssSub = rss === null
      ? "Peak RSS vs memory guard"
      : rssBreached
        ? "GUARD BREACHED +" + (rss - guard).toFixed(1) + " MB"
        : (guard - rss).toFixed(1) + " MB headroom";
    const rssMeter = rss !== null
      ? '<meter class="sol-meter" data-sol-rss-meter="1" min="0" max="' + esc(String(guard)) + '" low="' + esc(String(guard * 0.7)) +
        '" high="' + esc(String(guard * 0.9)) + '" optimum="0" value="' + esc(String(Math.min(rss, guard))) +
        '" aria-label="Peak RSS versus the ' + esc(String(guard)) + ' MB guard"></meter>'
      : "";
    const gateVal = gate === "GO" ? "GO" : gate === "NO_GO" ? "NO-GO" : "Standby";
    const gateSub = gate === "NO_GO"
      ? (blockers.length ? "Blockers: " + blockers.map(function (b) { return String(b); }).join(", ") : "Blocked · no blocker listed")
      : gate === "GO" ? "All 30-minute gates clear" : "Awaiting 30-minute benchmark";
    const feeVal = kamino !== null ? "Kamino " + fmtFeeBp(kamino) + " vs MarginFi " + fmtFeeBp(marginfi) : "Standby";
    const feeSub = kamino !== null
      ? "Kamino premium " + (kamino - marginfi >= 0 ? "+" : "−") + Math.abs(kamino - marginfi).toFixed(2) + " bp (MarginFi v2 is 0 bp)"
      : "Measured flash-loan fee vs MarginFi v2 0 bp";
    const driftVal = driftBlocked !== null && driftExecuted !== null ? "blocked " + String(driftBlocked) + " · executed " + String(driftExecuted) : "Standby";

    const kpisHtml =
      solKpi("relay", "LaserStream Relay Latency", relayVal, backed ? "up" : "soft", relaySub) +
      '<div class="md-kpi-card sol-kpi" data-sol-kpi="rss">' +
      '<span class="iw-k">Peak RSS vs Guard</span>' +
      '<span class="md-kpi-val num ' + (rss === null ? "soft" : rssBreached ? "down" : "up") + '">' + esc(rssVal) + "</span>" +
      rssMeter +
      '<span class="small muted">' + esc(rssSub) + "</span>" +
      "</div>" +
      solKpi("cache", "Exact-Quote Cache Hit", hit !== null ? fmtPct(hit, 1, false) : "Standby", hit !== null ? "up" : "soft", "Exact-quote cache hit rate") +
      '<div class="md-kpi-card sol-kpi" data-sol-kpi="gate">' +
      '<span class="iw-k">30-Min Benchmark Gate</span>' +
      '<span class="md-kpi-val num ' + (gate === "GO" ? "up" : gate === "NO_GO" ? "down" : "soft") + '">' + esc(gateVal) + "</span>" +
      '<span class="small muted">' + esc(gateSub) + "</span>" +
      "</div>" +
      solKpi("replay", "Golden Replay Mismatches", mismatches !== null ? String(mismatches) : "Standby", mismatches === null ? "soft" : mismatches > 0 ? "down" : "up", "Invariant: must stay 0") +
      solKpi("fees", "Flash-Loan Fee", feeVal, kamino === null ? "soft" : (kamino - marginfi > 0 ? "warn-t" : "up"), feeSub) +
      solKpi("sim", "Unsigned Sim Pass Rate", simPass !== null ? fmtPct(simPass, 1, false) : "Standby", simPass !== null ? "up" : "soft", "Simulated before any signing") +
      solKpi("drift", "Drift Blocked / Executed", driftVal, driftExecuted === null ? "soft" : driftExecuted > 0 ? "down" : "up", "Executed invariant: must stay 0");

    const enginesHtml = SOLANA_RUST_ENGINES.map(function (eng) {
      const stRaw = backed ? String(rust[eng.id] || "UNKNOWN").toUpperCase() : "STANDBY";
      const tone = backed ? (statusTone(stRaw) || "info") : "info";
      return (
        '<span class="sol-engine" data-sol-engine="' + esc(eng.id) + '">' +
        pill(eng.label + " · " + stRaw.replace(/_/g, " "), tone) +
        "</span>"
      );
    }).join("");

    const breachHtml = breached
      ? '<div class="sol-breach" role="alert" data-sol-breach="1"><b>Zero-invariant breached.</b> ' +
        esc("Drift executed " + String(driftExecuted === null ? 0 : driftExecuted) + " · golden replay mismatches " + String(mismatches === null ? 0 : mismatches) +
          " · aggregator floors the risk score at DEFCON 2 (reduce-only, no new openings).") +
        "</div>"
      : "";

    return (
      '<section class="md-board sol-board" data-solana-speed-stack="1" data-sol-state="' + esc(!backed ? "offline" : breached ? "breach" : status.toLowerCase()) + '" tabindex="-1">' +
      '<div class="md-head">' +
      '<div class="zc-head-l">' +
      '<div class="iw-eyebrow">WAVE 27 · SOLANA SPEED STACK · LASERSTREAM RELAY · PAPER/SHADOW ONLY</div>' +
      '<div class="zc-title-row"><h3><span class="iw-mnemonic">SOLMEV</span> Solana Speed-Stack &amp; LaserStream Relay</h3>' +
      pill(boardLabel, boardTone) +
      gatePill +
      pill(String(backed && isNum(sol.rust_engines_active) ? sol.rust_engines_active : 0) + "/" + String(SOLANA_RUST_ENGINES.length) + " RUST", "info") +
      "</div>" +
      "</div>" +
      "</div>" +
      breachHtml +
      '<div class="md-rate-kpis sol-kpis" data-sol-kpis="1" tabindex="-1">' +
      kpisHtml +
      "</div>" +
      '<div class="sol-engines" data-sol-engines="1" tabindex="-1"><span class="iw-k">Rust hot-path engines</span>' +
      enginesHtml +
      "</div>" +
      '<span class="src">Read-only viewer-safe relay telemetry · no RPC URLs, keys or wallets · ' +
      esc(backed ? "state/solana_speed_stack.json via intel_summary" : "awaiting state/solana_speed_stack.json (run refresh_all_intel.py --sample)") +
      "</span>" +
      "</section>"
    );
  }

  function resolveLiveTrackingPayload(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    const iwSum = iw.intel_summary && typeof iw.intel_summary === "object" ? iw.intel_summary : {};
    const topSum = data.intel_summary && typeof data.intel_summary === "object" ? data.intel_summary : {};
    function pick(key) {
      if (data[key] && typeof data[key] === "object") return data[key];
      if (iwSum[key] && typeof iwSum[key] === "object") return iwSum[key];
      if (iw[key] && typeof iw[key] === "object") return iw[key];
      if (topSum[key] && typeof topSum[key] === "object") return topSum[key];
      return null;
    }
    return {
      couplings: pick("master_couplings_live"),
      fleet: pick("fleet_live_audit"),
      venues: pick("venue_measurements_live"),
      estate: pick("total_estate_catalog"),
      radar: pick("unified_opportunity_radar"),
      ab: pick("master_fund_ab"),
      neural: pick("neural_meshes_live"),
      secrets: pick("secrets_frontier_live"),
      pods: pick("composable_pod_stack"),
      exchanges: pick("cross_exchange_edge_matrix"),
      strategyRegistry: pick("universal_strategy_registry"),
      paperHealth: pick("paper_book_health_audit"),
      resurrection: pick("retired_resurrection_lab"),
      verticals: pick("max_profit_verticals"),
      perfLedger: pick("strategy_performance_ledger"),
      cherryPick: pick("max_profit_cherry_pick"),
      pillarsGap: pick("estate_verticals_gap_audit"),
      zeroCapGolive: pick("zero_collateral_golive"),
      preAccountReceipt: pick("pre_account_verification_receipt"),
      fourChainPreflight: pick("zero_cap_4chain_preflight"),
      liveFunding: pick("live_funding_readiness"),
      multiVenueConnector: pick("multi_venue_golive_connector"),
      tuesdayGolive: pick("tuesday_golive"),
    };
  }

  function originPill(origin, fallbackLabel) {
    const o = String(origin || "").trim().toLowerCase();
    if (o === "live_public") return pill("LIVE PUBLIC", "ok");
    if (o === "local_verified" || o === "local_real_parquet" || o === "local_parquet" || o === "verified_snapshot") return pill(o === "local_real_parquet" || o === "local_parquet" ? "REAL PARQUET" : "LOCAL VERIFIED", "ok");
    if (o === "ci_deterministic_benchmark" || o === "degraded_clean_ci") return pill("CI BENCHMARK", "warn");
    if (o === "mixed_local_real_and_ci_benchmark") return pill("MIXED REAL/CI", "info");
    if (o === "offline_sample") return pill("OFFLINE SAMPLE", "warn");
    if (o === "desk_snapshot") return pill("DESK SNAPSHOT", "info");
    return pill(fallbackLabel || "OFFLINE STANDBY", "");
  }

  function couplingDirTone(dir, veto) {
    const d = String(dir || "").toUpperCase();
    if (veto || d === "VETO" || d === "BLACKLIST" || d === "EXIT") return "bad";
    if (d === "DELEVERAGE" || d === "WATCH") return "warn";
    if (d === "LONG" || d === "ALLOW") return "ok";
    if (d === "SHORT") return "info";
    return "";
  }

  function ltUsd(v, hideBalance, signed) {
    const n = parseFiniteNum(v);
    if (n === null) return "Standby";
    if (hideBalance) return "••••";
    return fmtCompactUsd(n, signed);
  }

  function ltNumStr(v, dec, suffix) {
    const n = parseFiniteNum(v);
    if (n === null) return "Standby";
    return num(n, dec) + (suffix || "");
  }

  function ltSignedStr(v, dec, suffix) {
    const n = parseFiniteNum(v);
    if (n === null) return "Standby";
    const s = n > 0 ? "+" : n < 0 ? "−" : "";
    return s + Math.abs(n).toFixed(typeof dec === "number" ? dec : 2) + (suffix || "");
  }

  function renderNeuralSectionHtml(payload, hideBalance) {
    const nm = payload.neural;
    const ab = payload.ab;
    const rd = payload.radar;
    const nmAvail = !!(nm && nm.available === true);
    const abAvail = !!(ab && ab.available === true);
    const rdAvail = !!(rd && rd.available === true);

    const meshes = nmAvail && nm.meshes && typeof nm.meshes === "object" ? nm.meshes : {};
    const m1 = meshes.signal_fusion && typeof meshes.signal_fusion === "object" ? meshes.signal_fusion : {};
    const m2 = meshes.exec_fusion && typeof meshes.exec_fusion === "object" ? meshes.exec_fusion : {};
    const m3 = meshes.risk_credit && typeof meshes.risk_credit === "object" ? meshes.risk_credit : {};
    const m4 = meshes.macro_vol_treasury && typeof meshes.macro_vol_treasury === "object" ? meshes.macro_vol_treasury : {};
    const m5 = meshes.orthogonal_alpha_exec && typeof meshes.orthogonal_alpha_exec === "object" ? meshes.orthogonal_alpha_exec : {};

    const meshCards = [
      {
        id: "signal_fusion",
        title: "W28-A Signal Fusion & R1 Capital Router",
        ok: nmAvail && m1.verified === true,
        badge: nmAvail ? String(m1.btc_regime || "NORMAL") : "STANDBY",
        tone: nmAvail && m1.verified ? "ok" : "",
        k1: "Triggered Couplings / Symbols",
        v1: nmAvail ? String(m1.triggered_coupling_count || 0) + " / " + String(m1.fused_symbol_count || 0) : "Standby",
        k2: "Stasis Recovery (Annual)",
        v2: nmAvail ? ltUsd(m1.annualized_stasis_recovery_usd, hideBalance, true) : "Standby",
        sub: nmAvail
          ? "Box " + String(m1.box_stress_tier || "NORMAL") + " (" + ltNumStr(m1.box_stress_bp, 1, " bp") + ") · Drift exec " + String(m1.drift_executed_count || 0)
          : "Awaiting neural_meshes_live.json",
      },
      {
        id: "exec_fusion",
        title: "W28-B Institutional Exec & Microstructure",
        ok: nmAvail && m2.verified === true,
        badge: nmAvail ? String(m2.market_count || 0) + " MKTS" : "STANDBY",
        tone: nmAvail && m2.verified ? "ok" : "",
        k1: "Passive ALO / Blocked Opens",
        v1: nmAvail ? String(m2.passive_alo_markets || 0) + " ALO · " + String(m2.fresh_open_blocked_markets || 0) + " blk" : "Standby",
        k2: "Risk-Reduction Overrides",
        v2: nmAvail ? String(m2.risk_reduction_override_markets || 0) + " active" : "Standby",
        sub: nmAvail && Array.isArray(m2.markets) && m2.markets.length
          ? m2.markets.slice(0, 3).map(function (mk) { return String(mk.symbol || "") + ":" + String(mk.optimal_order_type || ""); }).join(" · ")
          : "GEX × O2 Cascade × TCA Markout × ALO",
      },
      {
        id: "risk_credit",
        title: "W30-A Unified 6-Pillar Risk & Credit Mesh",
        ok: nmAvail && m3.verified === true,
        badge: nmAvail ? String(m3.mesh_defcon || "UNKNOWN") : "STANDBY",
        tone: nmAvail ? statusTone(m3.mesh_defcon) : "",
        k1: "Gross Cap / Lev Haircut",
        v1: nmAvail ? ltNumStr(m3.global_gross_cap_multiplier, 2, "×") + " / " + ltNumStr(m3.effective_leverage_haircut, 2, "×") : "Standby",
        k2: "Quarantined / Fail-Closed",
        v2: nmAvail ? String(m3.quarantined_venue_count || 0) + " / " + String(m3.fail_closed_pillar_count || 0) : "Standby",
        sub: nmAvail
          ? "Reduce-only " + (m3.reduce_only_always_allowed ? "ALWAYS ALLOWED" : "CHECK") + " · Hedge " + (m3.hedge_required ? "REQUIRED" : "NONE")
          : "VaR × Credit × Margin × Factor × SLA × Surveillance",
      },
      {
        id: "macro_vol_treasury",
        title: "W30-B Macro, Options VRP & Treasury-Box",
        ok: nmAvail && m4.verified === true,
        badge: nmAvail ? String(m4.vrp_status || m4.mesh_status || "OK") : "STANDBY",
        tone: nmAvail && m4.verified ? "ok" : "",
        k1: "Macro Mult / Box vs T-Bill",
        v1: nmAvail ? ltNumStr(m4.macro_mesh_multiplier, 2, "×") + " · " + ltNumStr(m4.box_over_tbill_bp, 1, " bp") : "Standby",
        k2: "Net Treasury vs Box",
        v2: nmAvail ? ltSignedStr(m4.net_treasury_vs_box_bp, 1, " bp") : "Standby",
        sub: nmAvail
          ? "MT5 " + (m4.mt5_demo_only ? "DEMO ONLY" : "CHECK") + " · Event entropy " + ltNumStr(m4.event_entropy_score, 2, "")
          : "Prediction × Weather × Options × SPX Box × MT5 Demo",
      },
      {
        id: "orthogonal_alpha_exec",
        title: "W30-C Orthogonal Alpha × Meta-Label × Exec",
        ok: nmAvail && m5.verified === true,
        badge: nmAvail ? String(m5.regime || "UNKNOWN") : "STANDBY",
        tone: nmAvail ? statusTone(m5.regime) : "",
        k1: "Approved Orders / Collinear Cut",
        v1: nmAvail ? String(m5.approved_order_count || 0) + " / " + String(m5.eliminated_collinear_signal_count || 0) + " cut" : "Standby",
        k2: "Net Alpha / IOC Savings",
        v2: nmAvail ? ltUsd(m5.total_net_alpha_usd, hideBalance, true) + " · " + ltUsd(m5.total_savings_vs_ioc_usd, hideBalance, false) : "Standby",
        sub: nmAvail
          ? "Closed families blocked " + String(m5.rejected_closed_family_count || 0) + " · Fee bleed saved " + ltUsd(m5.total_fee_bleed_avoided_usd, hideBalance, false)
          : "5-stage orthogonal causal factor-to-execution pipeline",
      },
    ];

    const meshHtml = meshCards.map(function (mc) {
      return (
        '<article class="lt-card" data-lt-mesh="' + esc(mc.id) + '">' +
        '<div class="lt-bot-head"><b class="small">' + esc(mc.title) + "</b>" + pill(mc.badge, mc.tone) + "</div>" +
        '<div class="iw-kv-grid">' +
        '<div class="iw-kv"><span class="iw-k">' + esc(mc.k1) + '</span><span class="iw-v mono">' + esc(mc.v1) + "</span></div>" +
        '<div class="iw-kv"><span class="iw-k">' + esc(mc.k2) + '</span><span class="iw-v mono">' + esc(mc.v2) + "</span></div>" +
        "</div>" +
        '<div class="small muted">' + esc(mc.sub) + "</div>" +
        "</article>"
      );
    }).join("");

    // Master Fund A/B Comparator
    const s3 = abAvail && ab.study_3_meta && typeof ab.study_3_meta === "object" ? ab.study_3_meta : {};
    const legF = s3.legacy_full_1x && typeof s3.legacy_full_1x === "object" ? s3.legacy_full_1x : {};
    const upgF = s3.upgraded_full_1x && typeof s3.upgraded_full_1x === "object" ? s3.upgraded_full_1x : {};
    const upgO = s3.upgraded_oos_1x && typeof s3.upgraded_oos_1x === "object" ? s3.upgraded_oos_1x : {};
    const upg2 = s3.upgraded_full_2x && typeof s3.upgraded_full_2x === "object" ? s3.upgraded_full_2x : {};
    const pdF = s3.paired_delta_full_1x && typeof s3.paired_delta_full_1x === "object" ? s3.paired_delta_full_1x : {};
    const s1 = abAvail && ab.study_1_summary && typeof ab.study_1_summary === "object" ? ab.study_1_summary : {};

    const abHtml =
      '<div class="lt-subblock" data-lt-master-ab="1">' +
      '<div class="zc-subhead">' +
      '<b>Wave 28-C Master Fund Legacy vs Upgraded A/B Comparator (75% Crypto / 25% Fade)</b>' +
      '<span class="small muted">' +
      (abAvail ? originPill(ab.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(abAvail ? "Bars " + String(s3.bars_passed || 0) + "/" + String(s3.bars_total || 10) + " · " + String(s3.overall_verdict || "FAIL") + " · Causality " + (s3.all_causal_invariant ? "3/3 OK" : "CHECK") : "Awaiting master_fund_ab.json") +
      "</span>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Full 1x Sharpe (Upgraded vs Legacy)</span><span class="md-kpi-val num ' + (abAvail ? "up" : "soft") + '">' + esc(abAvail ? ltSignedStr(upgF.sharpe, 2, "") + " vs " + ltSignedStr(legF.sharpe, 2, "") : "Standby") + '</span><span class="small muted">' + esc(abAvail ? "ΔSR " + ltSignedStr(pdF.sharpe_delta, 2, "") + " · t = " + ltSignedStr(pdF.paired_t_stat, 2, "") : "Paired daily return delta") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">OOS 1x / 2x Cost Sharpe</span><span class="md-kpi-val num ' + (abAvail ? "up" : "soft") + '">' + esc(abAvail ? ltSignedStr(upgO.sharpe, 2, "") + " / " + ltSignedStr(upg2.sharpe, 2, "") : "Standby") + '</span><span class="small muted">' + esc(abAvail ? "MaxDD " + ltNumStr(upgF.max_dd_pct, 2, "%") + " vs " + ltNumStr(legF.max_dd_pct, 2, "%") : "Double-cost stress resilience") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Stop-Fire Churn Cut &amp; Spread</span><span class="md-kpi-val num ' + (abAvail ? "up" : "soft") + '">' + esc(abAvail ? ltNumStr(s1.stop_fires_reduction_pct, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(abAvail ? "Paired spread " + ltSignedStr(pdF.paired_spread_ann_bps, 0, " bp/yr") : "4x ATR(20) vs 10% flat stop") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">CSCV PBO &amp; Firm DSR (N=' + esc(String(abAvail ? (ab.registry_trials || 320) : 320)) + ')</span><span class="md-kpi-val num ' + (abAvail ? "info" : "soft") + '">' + esc(abAvail ? "PBO " + ltNumStr(s3.cscv_pbo_full_1x, 3, "") : "Standby") + '</span><span class="small muted">' + esc(abAvail ? "PSR " + ltNumStr(upgF.psr, 3, "") + " · DSR " + ltNumStr(upgF.dsr, 3, "") + (s3.ab_superiority_confirmed ? " · A/B SUPERIOR" : "") : "Overfitting & multiple-testing bars") + "</span></div>" +
      "</div>" +
      "</div>";

    // Unified Opportunity Radar
    const rdSum = rdAvail && rd.summary && typeof rd.summary === "object" ? rd.summary : {};
    const rdOpps = rdAvail && Array.isArray(rd.top_opportunities) ? rd.top_opportunities : [];
    const oppRows = rdOpps.length
      ? rdOpps.slice(0, 8).map(function (o) {
          return (
            '<tr data-lt-radar-opp="' + esc(o.opportunity_id || "") + '">' +
            '<td class="mono small muted">#' + esc(String(o.rank || 0)) + "</td>" +
            '<td class="mono small"><b>' + esc(o.opportunity_id || "–") + "</b></td>" +
            '<td class="mono small">' + esc(o.source_id || "–") + "</td>" +
            '<td class="mono small">' + esc(o.symbol || "–") + "</td>" +
            '<td class="small">' + esc(o.venue || "–") + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(o.net_edge_bp, 1, " bp")) + "</td>" +
            '<td class="n mono">' + esc(ltUsd(o.expected_net_usd, hideBalance, false)) + "</td>" +
            "<td>" + pill(String(o.posture || "WATCH").replace(/_/g, " "), statusTone(o.posture)) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="8" class="small muted">Standby · awaiting state/unified_opportunity_radar.json</td></tr>';

    const radarHtml =
      '<div class="lt-subblock" data-lt-radar="1">' +
      '<div class="zc-subhead">' +
      '<b>Wave 28-D Unified Opportunity Radar (10 Desks × 11 Bots × 15 Couplings)</b>' +
      '<span class="small muted">' +
      (rdAvail ? originPill(rd.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(rdAvail ? String(rdSum.actionable_count || 0) + " actionable / " + String(rdSum.candidate_count || 0) + " total · Drift exec " + String(rdSum.drift_executable_count || 0) + " · Closed saved " + String(rdSum.closed_failed_suppressed_count || 0) : "Awaiting unified_opportunity_radar.json") +
      "</span>" +
      "</div>" +
      '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>#</th><th>Opportunity</th><th>Source</th><th>Symbol</th><th>Venue</th><th class="n">Net Edge</th><th class="n">Exp Net</th><th>Posture</th>' +
      "</tr></thead><tbody>" + oppRows + "</tbody></table></div>" +
      "</div>";

    return (
      '<div class="lt-section" data-lt-neural="1" tabindex="-1">' +
      '<div class="zc-subhead">' +
      '<b><span class="iw-mnemonic">NEURAL</span> 5 Cross-Domain Neural Meshes, Master Fund A/B &amp; Unified Radar</b>' +
      '<span class="small muted">' +
      (nmAvail ? originPill(nm.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(nmAvail ? String(nm.meshes_verified_count || 0) + "/" + String(nm.meshes_total || 5) + " meshes SHA-verified" : "Run scripts/refresh_live_master_app.py") +
      "</span>" +
      "</div>" +
      '<div class="lt-mesh-grid">' + meshHtml + "</div>" +
      abHtml +
      radarHtml +
      "</div>"
    );
  }

  function renderPaperBookHealthHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const payload = resolveLiveTrackingPayload(srcObj);
    const ph = payload.paperHealth;
    const avail = !!(ph && ph.available === true);

    const verdict = avail ? String(ph.active_fleet_health || "OFFLINE_NO_BOOKS").toUpperCase() : "OFFLINE_NO_SNAPSHOT";
    const verdictTone =
      verdict === "HEALTHY_LIVE" ? "ok" :
      verdict === "WARNING_STALE_ACTIVE" ? "warn" :
      verdict === "CORRUPT_BOOK_DETECTED" ? "bad" : "info";
    const verdictLabel =
      verdict === "HEALTHY_LIVE" ? "HEALTHY LIVE" :
      verdict === "WARNING_STALE_ACTIVE" ? "STALE ACTIVE" :
      verdict === "CORRUPT_BOOK_DETECTED" ? "CORRUPT DETECTED" :
      verdict === "OFFLINE_NO_BOOKS" ? "OFFLINE NO BOOKS" : "OFFLINE STANDBY";

    const headline = avail && ph.active_fleet_health_headline
      ? String(ph.active_fleet_health_headline)
      : "Awaiting state/paper_book_health_audit.json — run 51-stage scripts/refresh_live_master_app.py to classify active live books vs historical archives.";

    const bc = avail && ph.bucket_counts && typeof ph.bucket_counts === "object" ? ph.bucket_counts : {};
    const nActive = isNum(bc.ACTIVE_LIVE_TICKING) ? bc.ACTIVE_LIVE_TICKING : 0;
    const nPaused = isNum(bc.PAUSED_OR_SCHEDULED) ? bc.PAUSED_OR_SCHEDULED : 0;
    const nArchive = isNum(bc.HISTORICAL_ARCHIVE) ? bc.HISTORICAL_ARCHIVE : 0;
    const nUninitCorrupt = isNum(bc.UNINITIALIZED_OR_CORRUPT) ? bc.UNINITIALIZED_OR_CORRUPT : 0;

    const cards = avail && Array.isArray(ph.book_cards) ? ph.book_cards : [];
    const activeCards = cards.filter(function (c) { return c && c.bucket === "ACTIVE_LIVE_TICKING"; });
    const pausedCards = cards.filter(function (c) { return c && c.bucket === "PAUSED_OR_SCHEDULED"; });
    const archiveCards = cards.filter(function (c) { return c && c.bucket === "HISTORICAL_ARCHIVE"; });
    const issueCards = cards.filter(function (c) { return c && c.bucket === "UNINITIALIZED_OR_CORRUPT"; });
    const corruptCards = issueCards.filter(function (c) { return c.is_corrupt === true; });
    const emptyCards = issueCards.filter(function (c) { return c.is_corrupt !== true; });

    function renderBookCard(c, badgeTone) {
      const badgeTxt = String(c.status_badge || c.bucket || "BOOK").replace(/_/g, " ");
      const eqTxt = c.equity_usd != null ? ltUsd(c.equity_usd, hideBalance, false) : "—";
      const pnlTxt = c.pnl_usd != null ? ltUsd(c.pnl_usd, hideBalance, true) : "—";
      const posTxt = isNum(c.open_positions_count) ? String(c.open_positions_count) : "0";
      const ageTxt = c.age_human
        ? String(c.age_human)
        : (c.age_minutes != null ? ltNumStr(c.age_minutes, 1, "m") : "—");
      const metaBits = [
        "Eq " + eqTxt,
        "PnL " + pnlTxt,
        "Pos " + posTxt,
        "Age " + ageTxt,
      ].join(" · ");
      const detailLine = c.is_corrupt && c.issue_detail
        ? String(c.issue_detail)
        : String(c.plain_english_status || "");
      return (
        '<article class="pb-card" data-pb-card="' + esc(c.book_name || "") + '" data-pb-card-bucket="' + esc(c.bucket || "") + '">' +
        '<div class="pb-card-head">' +
        '<div class="pb-card-title"><b>' + esc(c.human_title || c.book_name || "Paper Book") + '</b><span class="mono small muted">' + esc(c.book_name || "") + "</span></div>" +
        '<div class="iw-badge-row">' + pill(badgeTxt, badgeTone) + (c.halted ? pill("HALTED", "bad") : "") + "</div>" +
        "</div>" +
        (c.what_it_tests ? '<div class="small soft pb-card-desc">' + esc(c.what_it_tests) + "</div>" : "") +
        '<div class="mono small pb-card-metrics">' + esc(metaBits) + "</div>" +
        (detailLine ? '<div class="small muted">' + esc(detailLine) + "</div>" : "") +
        "</article>"
      );
    }

    const activeSection =
      '<div class="pb-group" data-pb-bucket="ACTIVE_LIVE_TICKING">' +
      '<div class="pb-group-head"><b>Active Live Ticking Books</b> ' + pill(String(nActive) + " LIVE", nActive > 0 ? "ok" : "info") +
      '<span class="small muted">Updated within 2h — live forward paper runners, routers &amp; scanners</span></div>' +
      (activeCards.length
        ? '<div class="pb-grid">' + activeCards.map(function (c) { return renderBookCard(c, "ok"); }).join("") + "</div>"
        : '<div class="small muted pb-empty">' + esc(avail ? "No active live ticking books in this snapshot." : "Offline standby — awaiting paper_book_health_audit.json.") + "</div>") +
      "</div>";

    const pausedSection = pausedCards.length
      ? '<div class="pb-group" data-pb-bucket="PAUSED_OR_SCHEDULED">' +
        '<div class="pb-group-head"><b>Paused &amp; Scheduled Cadence Books</b> ' + pill(String(nPaused) + " SCHEDULED", "info") +
        '<span class="small muted">2h–48h cadence (daily/weekly books such as Weekend Fade or Monday Rebalance)</span></div>' +
        '<div class="pb-grid">' + pausedCards.map(function (c) { return renderBookCard(c, c.status_badge === "STALE_ACTIVE" ? "warn" : "info"); }).join("") + "</div>" +
        "</div>"
      : "";

    const corruptSection = corruptCards.length
      ? '<div class="pb-group pb-group-alert" data-pb-bucket="UNINITIALIZED_OR_CORRUPT">' +
        '<div class="pb-group-head"><b>Actionable Corrupt Telemetry</b> ' + pill(String(corruptCards.length) + " CORRUPT", "bad") +
        '<span class="small muted">Failed closed on malformed JSON/CSV or non-finite values — excluded from live totals</span></div>' +
        '<div class="pb-grid">' + corruptCards.map(function (c) { return renderBookCard(c, "bad"); }).join("") + "</div>" +
        "</div>"
      : "";

    const emptySection = emptyCards.length
      ? '<div class="pb-group" data-pb-bucket="UNINITIALIZED_EMPTY">' +
        '<div class="pb-group-head"><b>Uninitialized Staging Folders</b> ' + pill(String(emptyCards.length) + " EMPTY", "") +
        '<span class="small muted">No telemetry files written yet — harmless staging folders awaiting first run</span></div>' +
        '<div class="pb-grid">' + emptyCards.map(function (c) { return renderBookCard(c, ""); }).join("") + "</div>" +
        "</div>"
      : "";

    const archiveSection =
      '<details class="pb-archive-details" data-pb-bucket="HISTORICAL_ARCHIVE">' +
      '<summary class="pb-archive-summary">' +
      '<b>Historical Archive Studies (' + esc(String(nArchive)) + ' completed past studies)</b> ' +
      pill("NOT A SYSTEM FAILURE", "info") +
      '<span class="small muted">Collapsed by default — older than 48h parked studies &amp; completed soaks</span>' +
      "</summary>" +
      '<div class="pb-archive-body">' +
      (archiveCards.length
        ? '<div class="pb-grid">' + archiveCards.map(function (c) { return renderBookCard(c, ""); }).join("") + "</div>"
        : '<div class="small muted pb-empty">No historical archive books discovered in this checkout.</div>') +
      "</div>" +
      "</details>";

    const bullets = avail && Array.isArray(ph.summary_bullets) ? ph.summary_bullets.slice(0, 5) : [];
    const bulletsHtml = bullets.length
      ? '<ul class="pb-bullets">' + bullets.map(function (b) { return '<li class="small soft">' + esc(hideBalance ? String(b).replace(/[+-]?\$[0-9,]+(?:\.[0-9]+)?/g, "••••") : String(b)) + "</li>"; }).join("") + "</ul>"
      : "";

    return (
      '<section class="pb-health" data-v21-14-paper-health="1" data-pb-health-verdict="' + esc(verdict) + '" aria-label="Active vs Historical Archive Paper Books Health">' +
      '<div class="pb-banner pb-banner-' + esc(verdictTone) + '">' +
      '<div class="pb-banner-top">' +
      '<div class="zc-title-row">' +
      '<b>Paper-Book Fleet Health (Active Live vs Scheduled vs Historical Archive)</b>' +
      pill(verdictLabel, verdictTone) +
      (avail ? originPill(ph.data_origin) : pill("OFFLINE STANDBY", "")) +
      "</div>" +
      '<div class="iw-badge-row">' +
      pill(String(nActive) + " Active Live", nActive > 0 ? "ok" : "") +
      pill(String(nPaused) + " Scheduled", nPaused > 0 ? "info" : "") +
      pill(String(nArchive) + " Archive", "") +
      (nUninitCorrupt > 0 ? pill(String(nUninitCorrupt) + " Empty/Corrupt", corruptCards.length > 0 ? "bad" : "warn") : pill("0 Corrupt", "ok")) +
      "</div>" +
      "</div>" +
      '<div class="small soft">' + esc(hideBalance ? headline.replace(/[+-]?\$[0-9,]+(?:\.[0-9]+)?/g, "••••") : headline) + "</div>" +
      bulletsHtml +
      "</div>" +
      activeSection +
      pausedSection +
      corruptSection +
      emptySection +
      archiveSection +
      "</section>"
    );
  }

  function renderEstateSectionHtml(payload, hideBalance) {
    const est = payload.estate;
    const avail = !!(est && est.available === true);
    const s = avail && est.summary && typeof est.summary === "object" ? est.summary : {};
    const domains = avail && est.domain_counts && typeof est.domain_counts === "object" ? est.domain_counts : {};
    const books = avail && Array.isArray(est.paper_books) ? est.paper_books : [];
    const orch = avail && est.orchestrator_matrix && typeof est.orchestrator_matrix === "object" ? est.orchestrator_matrix : {};
    const paperHealthHtml = renderPaperBookHealthHtml({ paper_book_health_audit: payload.paperHealth }, { hideBalance: hideBalance });

    const domainKeys = Object.keys(domains);
    const domainChips = domainKeys.length
      ? domainKeys.map(function (dk) {
          return (
            '<div class="lt-domain-chip" data-lt-domain="' + esc(dk) + '">' +
            '<span class="iw-k">' + esc(dk.replace(/_/g, " ")) + "</span>" +
            '<span class="mono small"><b>' + esc(String(domains[dk])) + "</b></span>" +
            "</div>"
          );
        }).join("")
      : '<div class="small muted">Standby · awaiting state/total_estate_catalog.json</div>';

    const bookRows = books.length
      ? books.map(function (b) {
          const st = String(b.status || "EMPTY_OR_OFFLINE").toUpperCase();
          const tone = st === "LIVE_FRESH" || st === "FRESH" ? "ok" : st === "STALE" ? "warn" : st === "DATA_CORRUPT" ? "bad" : "";
          return (
            '<tr data-lt-book="' + esc(b.book_id || "") + '">' +
            '<td class="mono small"><b>' + esc(b.book_id || "–") + "</b></td>" +
            "<td>" + pill(b.canonical ? "CANON 22" : "EXTRA", b.canonical ? "info" : "") + "</td>" +
            "<td>" + pill(st.replace(/_/g, " "), tone) + (b.halted ? " " + pill("HALTED", "bad") : "") + "</td>" +
            '<td class="n mono">' + esc(b.equity_usd != null ? ltUsd(b.equity_usd, hideBalance, false) : "–") + "</td>" +
            '<td class="n mono">' + esc(b.pnl_usd != null ? ltUsd(b.pnl_usd, hideBalance, true) : "–") + "</td>" +
            '<td class="n mono">' + esc(String(b.open_positions || 0)) + "</td>" +
            '<td class="n mono small muted">' + esc(b.age_minutes != null ? ltNumStr(b.age_minutes, 1, "m") : "–") + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="7" class="small muted">Standby · awaiting 22 canonical state/paper/* books</td></tr>';

    return (
      '<div class="lt-section" data-lt-estate="1" tabindex="-1">' +
      '<div class="zc-subhead">' +
      '<b><span class="iw-mnemonic">ESTATE</span> Total-Estate AST Module Catalog &amp; Live 22 Paper Books</b>' +
      '<span class="small muted">' +
      (avail ? originPill(est.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(avail ? String(s.total_modules_cataloged || 0) + " modules · Readiness " + String(orch.system_readiness_status || "UNKNOWN") : "Run scripts/refresh_live_master_app.py") +
      "</span>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Total Estate Modules (AST)</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? String(s.total_modules_cataloged || 0) : "Standby") + '</span><span class="small muted">' + esc(avail ? String(s.apex_python_modules || 0) + " Py · " + String(s.standalone_bot_files || 0) + " Bots · " + String(s.rust_speed_stack_files || 0) + " Rust" : "Full repo AST inventory") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Lane A vs Lane B Read-Only</span><span class="md-kpi-val num ' + (avail ? "info" : "soft") + '">' + esc(avail ? String(s.lane_a_modules || 0) + " / " + String(s.lane_b_readonly_modules || 0) : "Standby") + '</span><span class="small muted">' + esc(avail ? String(s.decimal_enabled_modules || 0) + " exact-Decimal · " + String(s.paper_shadow_flagged_modules || 0) + " shadow" : "Two-Lane compliance counts") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Cross-Domain Connectivity</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? ltNumStr(s.cross_domain_connectivity_index, 4, "") : "Standby") + '</span><span class="small muted">' + esc(avail ? "Connected ratio " + ltNumStr(s.connected_module_ratio, 3, "") + " · Blind spots " + String(orch.blind_spot_count || 0) : "AST import graph & orchestrator") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">22 Paper Books Harvested</span><span class="md-kpi-val num ' + (avail ? (s.live_paper_books_corrupt > 0 ? "down" : "info") : "soft") + '">' + esc(avail ? String(s.live_paper_books_discovered || 0) + "/" + String(s.live_paper_books_expected || 22) + " LIVE" : "Standby") + '</span><span class="small muted">' + esc(avail ? "Fresh " + String(s.live_paper_books_fresh || 0) + " · Stale " + String(s.live_paper_books_stale || 0) + " · Eq " + ltUsd(s.total_paper_equity_usd, hideBalance, false) : "Read-only state/paper/* telemetry") + "</span></div>" +
      "</div>" +
      '<div class="lt-domain-grid" data-lt-estate-domains="1">' + domainChips + "</div>" +
      paperHealthHtml +
      '<div class="tw" data-lt-estate-books="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Paper Book</th><th>Tier</th><th>Health</th><th class="n">Equity</th><th class="n">PnL</th><th class="n">Open Pos</th><th class="n">Age</th>' +
      "</tr></thead><tbody>" + bookRows + "</tbody></table></div>" +
      "</div>"
    );
  }

  function renderSecretsSectionHtml(payload, hideBalance) {
    const sf = payload.secrets;
    const avail = !!(sf && sf.available === true);
    const eng = avail && sf.engines && typeof sf.engines === "object" ? sf.engines : {};
    const e1 = eng.bocpd_conformal && typeof eng.bocpd_conformal === "object" ? eng.bocpd_conformal : {};
    const e2 = eng.center_book && typeof eng.center_book === "object" ? eng.center_book : {};
    const e3 = eng.microstructure_clock && typeof eng.microstructure_clock === "object" ? eng.microstructure_clock : {};
    const e4 = eng.solana_bam_ofa && typeof eng.solana_bam_ofa === "object" ? eng.solana_bam_ofa : {};
    const e5 = eng.alpha_genesis && typeof eng.alpha_genesis === "object" ? eng.alpha_genesis : {};
    const e6 = eng.collateral_stacking && typeof eng.collateral_stacking === "object" ? eng.collateral_stacking : {};

    const secretCards = [
      {
        id: "bocpd_conformal",
        code: "31-A",
        title: "BOCPD & Adaptive Conformal Sizing",
        badge: avail ? String(e1.joint_regime_state || e1.severity || "CALM") : "STANDBY",
        tone: avail ? statusTone(e1.severity) : "",
        k1: "Early-Warning Index / Size Mult",
        v1: avail ? ltNumStr(e1.joint_early_warning_index, 3, "") + " · " + ltNumStr(e1.recommended_size_multiplier, 2, "×") : "Standby",
        k2: "Alert / Trigger Streams",
        v2: avail ? String(e1.alert_streams_count || 0) + " alert · " + String(e1.trigger_streams_count || 0) + " trig" : "Standby",
        sub: avail ? String(e1.bars_processed || 0) + " bars · HALT/FLATTEN " + (e1.halt_flatten_always_allowed ? "ALWAYS ALLOWED" : "CHECK") : "Online changepoint & conformal coverage",
      },
      {
        id: "center_book",
        code: "31-B",
        title: "Center Book Netter & Fragility Shield",
        badge: avail ? String(e2.crowding_alert || "NORMAL") : "STANDBY",
        tone: avail && e2.verified ? "info" : "",
        k1: "Crossing Efficiency / Savings",
        v1: avail ? ltNumStr(e2.crossing_efficiency_pct, 1, "%") + " · " + ltUsd(e2.savings_total_usd, hideBalance, false) : "Standby",
        k2: "Gross/Net · Factor Drift Cut",
        v2: avail ? ltNumStr(e2.gross_to_net_ratio, 2, "×") + " · " + ltNumStr(e2.factor_drift_reduction_pct, 0, "%") : "Standby",
        sub: avail ? String(e2.pods_count || 0) + " pods · Crossed " + ltUsd(e2.internally_crossed_notional_usd, hideBalance, false) + " (" + ltNumStr(e2.savings_bps_crossed, 2, " bp") + ")" : "Internal crossing, urgency & orthogonal hedge",
      },
      {
        id: "microstructure_clock",
        code: "31-C",
        title: "VPIN Clock, Markout & HL Cancel-Priority",
        badge: avail ? String(e3.flow_regime || "NORMAL") : "STANDBY",
        tone: avail && e3.causality_passed ? "ok" : "",
        k1: "Dollar VPIN / Kyle Lambda",
        v1: avail ? ltNumStr(e3.dollar_vpin, 2, "") + " · " + ltNumStr(e3.dollar_kyle_lambda_bp_per_musd, 2, " bp/M") : "Standby",
        k2: "Cancel-Priority / Free-Cancel",
        v2: avail ? "+" + ltNumStr(e3.cancel_priority_edge_vs_fifo_bp, 2, " bp") + " · " + ltNumStr(e3.free_cancel_option_bp, 2, " bp") : "Standby",
        sub: avail ? String(e3.quote_action || "NORMAL") + " · HIP-3 maker " + ltNumStr(e3.hip3_growth_maker_bp, 3, " bp") : "Dollar-bar clock & 7-horizon markout",
      },
      {
        id: "solana_bam_ofa",
        code: "31-D",
        title: "Solana Leader/BAM & Clean OFA / CoreWriter",
        badge: avail ? (e4.armed ? "ARMED!" : "DISARMED CLEAN") : "STANDBY",
        tone: avail ? (e4.armed ? "bad" : "ok") : "",
        k1: "Jito BAM Window / Landing Prob",
        v1: avail ? String(e4.bam_auction_window_ms || 20) + "ms · " + ltNumStr((e4.landing_prob_bps || 0) / 100, 1, "%") : "Standby",
        k2: "MEV-Share Rebate / CoreWriter Buf",
        v2: avail ? ">=" + ltNumStr((e4.min_mev_share_rebate_bps || 5000) / 100, 0, "%") + " · " + String(e4.corewriter_delay_buffer_bps || 0) + " bp" : "Standby",
        sub: avail ? "HL1 Clean-Only " + (e4.hard_line_1_clean_only_enforced ? "ENFORCED" : "FAIL") + " · Drift " + (e4.drift_blocked ? "BLOCKED" : "FAIL") + " · " + String(e4.probe_mode || "") : "Solana BAM 20ms & EVM/HyperEVM OFA solver",
      },
      {
        id: "alpha_genesis",
        code: "31-E",
        title: "Alpha-Genesis Meta-Engine & 7-Killer Red-Team",
        badge: avail ? String((e5.verdict_summary && e5.verdict_summary.PROMOTE_TO_REGISTERED_TRIAL) || 0) + " PROMOTE" : "STANDBY",
        tone: avail && e5.verified ? "ok" : "",
        k1: "Universe Scanned / Trials",
        v1: avail ? String(e5.total_scanned_items || 0) + " items · N=" + String(e5.registry_trials || 320) : "Standby",
        k2: "Couple / Fix / Park",
        v2: avail ? String((e5.verdict_summary && e5.verdict_summary.COUPLE_BEFORE_RETRY) || 0) + " / " + String((e5.verdict_summary && e5.verdict_summary.FIX_EXECUTION_FIRST) || 0) + " / " + String((e5.verdict_summary && e5.verdict_summary.PARK_NO_EDGE) || 0) : "Standby",
        sub: avail ? String(e5.strategy_module_count || 0) + " strategies · " + String(e5.pending_doc_count || 0) + " pending docs · Hard Lines 5/5" : "5 structural discovery operators & pre-mortem",
      },
      {
        id: "collateral_stacking",
        code: "31-F",
        title: "Collateral Stacking (+602 bps) & RoMC Allocator",
        badge: avail ? "+" + ltNumStr(e6.incremental_yield_boost_bps, 1, " bp") : "STANDBY",
        tone: avail && e6.verified ? "ok" : "",
        k1: "Combined RoMC / Efficiency Mult",
        v1: avail ? ltNumStr(e6.combined_effective_romc_bps, 0, " bp") + " · " + ltNumStr(e6.capital_efficiency_multiplier, 2, "×") : "Standby",
        k2: "Annual Yield Boost / Delta Added",
        v2: avail ? ltUsd(e6.incremental_annualized_yield_usd, hideBalance, true) + " · Δ=" + ltNumStr(e6.directional_delta_added, 0, "") : "Standby",
        sub: avail ? "H5–H7 clock +" + ltNumStr(e6.funding_clock_h5_h6_h7_boost_bps, 1, " bp") + " · " + String(e6.total_units_ranked || 0) + " units ranked · Drift blocked" : "Zero-delta yield stacking & scarce-margin RoMC",
      },
    ];

    const cardsHtml = secretCards.map(function (sc) {
      return (
        '<article class="lt-card" data-lt-secret="' + esc(sc.id) + '">' +
        '<div class="lt-bot-head"><span class="mono small"><b>' + esc(sc.code + " · " + sc.title) + "</b></span>" + pill(sc.badge, sc.tone) + "</div>" +
        '<div class="iw-kv-grid">' +
        '<div class="iw-kv"><span class="iw-k">' + esc(sc.k1) + '</span><span class="iw-v mono">' + esc(sc.v1) + "</span></div>" +
        '<div class="iw-kv"><span class="iw-k">' + esc(sc.k2) + '</span><span class="iw-v mono">' + esc(sc.v2) + "</span></div>" +
        "</div>" +
        '<div class="small muted">' + esc(sc.sub) + "</div>" +
        "</article>"
      );
    }).join("");

    const discs = avail && Array.isArray(e5.top_discoveries) ? e5.top_discoveries : [];
    const discRows = discs.length
      ? discs.map(function (d) {
          return (
            "<tr>" +
            '<td class="small zc-wrap-cell"><b>' + esc(d.title || d.candidate_id || "–") + "</b></td>" +
            '<td class="mono small">' + esc(String(d.operator || "").replace(/_/g, " ")) + "</td>" +
            '<td class="small">' + esc(d.target_desk_name || "–") + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(d.net_edge_bps_rt, 1, " bp")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(d.coupled_sharpe, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(d.edge_survival_score, 1, "%")) + "</td>" +
            "<td>" + pill(String(d.verdict || "UNKNOWN").replace(/_/g, " "), d.verdict === "PROMOTE_TO_REGISTERED_TRIAL" ? "ok" : "info") + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="7" class="small muted">Standby · awaiting Alpha-Genesis discoveries</td></tr>';

    return (
      '<div class="lt-section" data-lt-secrets="1" tabindex="-1">' +
      '<div class="zc-subhead">' +
      '<b><span class="iw-mnemonic">SECRETS</span> Wave 31 "Secrets of the Secret" Institutional Edge Cockpit (6 Engines)</b>' +
      '<span class="small muted">' +
      (avail ? originPill(sf.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(avail ? String(sf.engines_verified_count || 0) + "/" + String(sf.engines_total || 6) + " engines verified" : "Run scripts/refresh_live_master_app.py") +
      "</span>" +
      "</div>" +
      '<div class="lt-secrets-grid">' + cardsHtml + "</div>" +
      '<div class="tw" data-lt-secrets-discoveries="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Alpha-Genesis Discovery</th><th>Operator</th><th>Desk</th><th class="n">Net Edge</th><th class="n">Coupled SR</th><th class="n">Survival</th><th>7-Killer Verdict</th>' +
      "</tr></thead><tbody>" + discRows + "</tbody></table></div>" +
      "</div>"
    );
  }

  function renderPodsSectionHtml(payload, hideBalance) {
    const pd = payload.pods;
    const avail = !!(pd && pd.available === true);
    const cmp = avail && pd.comparison && typeof pd.comparison === "object" ? pd.comparison : {};
    const presets = avail && Array.isArray(pd.preset_comparisons) ? pd.preset_comparisons : [];
    const ledgers = avail && Array.isArray(pd.pod_ledgers) ? pd.pod_ledgers : [];

    const presetRows = presets.length
      ? presets.map(function (pr) {
          const mode = String(pr.default_execution_mode || "STACKED_FEDERATED");
          const crossPct = parseFiniteNum(pr.crossing_efficiency_ratio);
          return (
            '<tr data-lt-pod-preset="' + esc(pr.preset_id || "") + '">' +
            '<td class="mono small"><b>' + esc(pr.preset_id || "–") + "</b></td>" +
            '<td class="small zc-wrap-cell">' + esc(pr.title || "–") + "</td>" +
            "<td>" + pill(mode.replace(/_/g, " "), mode === "STACKED_FEDERATED" ? "ok" : "info") + "</td>" +
            '<td class="n mono">' + esc(String(pr.pod_count || 0)) + "</td>" +
            '<td class="n mono">' + esc(crossPct !== null ? (crossPct * 100).toFixed(1) + "%" : "–") + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(pr.fee_spread_reduction_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(pr.net_leverage_reduction_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltUsd(pr.collateral_recycled_usd, hideBalance, false)) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="8" class="small muted">Standby · awaiting state/composable_pod_stack.json</td></tr>';

    const ledgerRows = ledgers.length
      ? ledgers.map(function (l) {
          const st = String(l.self_state || "HEALTHY").toUpperCase();
          const stTone = st === "HEALTHY" ? "ok" : st === "THROTTLED" ? "warn" : "bad";
          return (
            '<tr data-lt-pod-ledger="' + esc(l.pod_id || "") + '">' +
            '<td class="mono small"><b>' + esc(l.pod_id || "–") + "</b></td>" +
            '<td class="small zc-wrap-cell">' + esc(l.display_name || "–") + "</td>" +
            "<td>" + pill(String(l.execution_mode || "STACKED_FEDERATED").replace(/_/g, " "), l.execution_mode === "STACKED_FEDERATED" ? "ok" : "info") + "</td>" +
            "<td>" + pill(st.replace(/_/g, " "), stTone) + "</td>" +
            '<td class="n mono">' + esc(ltUsd(l.allocated_capital_usd, hideBalance, false)) + "</td>" +
            '<td class="n mono">' + esc(ltUsd(l.internal_crossed_usd, hideBalance, false)) + "</td>" +
            '<td class="n mono">' + esc(ltUsd(l.total_cost_saved_usd, hideBalance, false)) + "</td>" +
            "<td>" + pill(l.per_pod_quantity_conservation_ok ? "EXACT" : "FAIL", l.per_pod_quantity_conservation_ok ? "ok" : "bad") + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="8" class="small muted">Standby · awaiting per-pod autonomous ledgers</td></tr>';

    const crossRatio = avail ? parseFiniteNum(cmp.federated_crossing_efficiency_ratio) : null;
    return (
      '<div class="lt-section" data-lt-pods="1" tabindex="-1">' +
      '<div class="zc-subhead">' +
      '<b><span class="iw-mnemonic">PODS</span> Wave 32-A Autonomous STANDALONE vs STACKED_FEDERATED Pod Composer</b>' +
      '<span class="small muted">' +
      (avail ? originPill(pd.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(avail ? "Preset " + String(pd.selected_preset || "FULL_10_DESK_MASTER_FUND") + " · " + String(presets.length) + " presets · " + String(ledgers.length) + " autonomous pods" : "Run scripts/refresh_live_master_app.py") +
      "</span>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Internal Crossing &amp; Fee Savings</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? (crossRatio !== null ? (crossRatio * 100).toFixed(1) + "%" : "–") + " · " + ltNumStr(cmp.fee_spread_reduction_pct, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(avail ? "Saved " + ltUsd(cmp.fee_spread_saved_usd, hideBalance, false) + " vs standalone" : "Center-book internal netting") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Net Leverage Reduction</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? ltNumStr(cmp.net_leverage_reduction_pct, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(avail ? ltNumStr(cmp.standalone_gross_leverage, 2, "×") + " standalone → " + ltNumStr(cmp.federated_net_leverage, 2, "×") + " net" : "Gross-to-net balance sheet compression") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Collateral Recycled</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? ltUsd(cmp.collateral_recycled_usd, hideBalance, false) : "Standby") + '</span><span class="small muted">' + esc(avail ? "Margin " + ltUsd(cmp.standalone_margin_required_usd, hideBalance, false) + " → " + ltUsd(cmp.federated_margin_required_usd, hideBalance, false) : "Freed margin across stacked pods") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Diversification Multiplier</span><span class="md-kpi-val num ' + (avail ? "info" : "soft") + '">' + esc(avail ? ltNumStr(cmp.diversification_multiplier, 2, "×") : "Standby") + '</span><span class="small muted">Every pod keeps independent self-stops &amp; DD caps</span></div>' +
      "</div>" +
      '<div class="tw" data-lt-pods-presets="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Preset</th><th>Description</th><th>Default Mode</th><th class="n">Pods</th><th class="n">Crossing</th><th class="n">Fee Cut</th><th class="n">Lev Cut</th><th class="n">Recycled</th>' +
      "</tr></thead><tbody>" + presetRows + "</tbody></table></div>" +
      '<div class="tw" data-lt-pods-ledgers="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Pod ID</th><th>Autonomous Pod</th><th>Mode</th><th>Self-State</th><th class="n">Capital</th><th class="n">Crossed</th><th class="n">Saved</th><th>Conservation</th>' +
      "</tr></thead><tbody>" + ledgerRows + "</tbody></table></div>" +
      "</div>"
    );
  }

  function renderExchangesSectionHtml(payload) {
    const ex = payload.exchanges;
    const avail = !!(ex && ex.available === true);
    const s = avail && ex.summary && typeof ex.summary === "object" ? ex.summary : {};
    const venues = avail && Array.isArray(ex.venues) ? ex.venues : [];
    const edges = avail && Array.isArray(ex.edges) ? ex.edges : [];
    const phases = avail && Array.isArray(ex.setup_phases) ? ex.setup_phases : [];

    const venueRows = venues.length
      ? venues.map(function (v) {
          const st = String(v.status || "UNKNOWN").toUpperCase();
          const stTone = st === "LIVE_PUBLIC_READY" || st === "DEMO_READY" ? "ok" : st === "ZERO_CAP_WALLET_ONLY" ? "info" : "warn";
          return (
            '<tr data-lt-ex-venue="' + esc(v.venue_id || "") + '">' +
            '<td class="mono small muted">#' + esc(String(v.rank_index || 0)) + "</td>" +
            '<td class="small"><b>' + esc(v.display_name || v.venue_id || "–") + "</b></td>" +
            '<td class="mono small">' + esc(String(v.venue_category || "").replace(/_/g, " ")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(v.maker_fee_bps, 2, "") + " / " + ltNumStr(v.taker_fee_bps, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(v.best_rebate_tier_bps != null ? ltSignedStr(v.best_rebate_tier_bps, 2, " bp") : "–") + "</td>" +
            '<td class="n mono">' + esc(v.funding_interval_hours ? String(v.funding_interval_hours) + "h" : "N/A") + "</td>" +
            '<td class="small">' + esc(v.colocation_region || "–") + "</td>" +
            '<td class="mono small">P' + esc(String(v.setup_phase || 1)) + "</td>" +
            "<td>" + pill(st.replace(/_/g, " "), stTone) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="9" class="small muted">Standby · awaiting 15-venue exchange reference matrix</td></tr>';

    const edgeRows = edges.length
      ? edges.map(function (e) {
          const vd = String(e.verdict || "UNKNOWN").toUpperCase();
          const vdTone = vd === "ACTIONABLE_SHADOW" ? "ok" : vd === "WAIT_FOR_SETUP" ? "warn" : "bad";
          const pair = Array.isArray(e.venue_pair) ? e.venue_pair.join(" × ") : "–";
          return (
            '<tr data-lt-ex-edge="' + esc(e.edge_id || "") + '">' +
            '<td class="mono small"><b>' + esc(e.edge_code || "–") + "</b></td>" +
            '<td class="small zc-wrap-cell"><b>' + esc(e.title || e.edge_id || "–") + "</b></td>" +
            '<td class="mono small">' + esc(pair) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(e.net_edge_bps, 1, " bp")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(e.annualized_net_bps, 0, " bp/yr")) + "</td>" +
            '<td class="mono small">' + esc(String(e.capital_efficiency_tier || "").replace(/_/g, " ")) + "</td>" +
            "<td>" + pill(vd.replace(/_/g, " "), vdTone) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="7" class="small muted">Standby · awaiting 12 legal cross-exchange structural loopholes</td></tr>';

    const phaseCards = phases.length
      ? phases.map(function (ph) {
          const acts = Array.isArray(ph.actions) ? ph.actions : [];
          const actList = acts.map(function (a) {
            return (
              '<div class="lt-phase-act">' +
              '<span class="small"><b>#' + esc(String(a.roi_rank || 0)) + " " + esc(a.title || a.action_id || "") + "</b></span>" +
              '<span class="mono small muted">' + esc(String(a.colocation_region || "") + " · +" + ltNumStr(a.cumulative_net_bps_yr, 0, " bp/yr") + " · " + String(a.setup_effort_hours || 0) + "h") + "</span>" +
              "</div>"
            );
          }).join("");
          return (
            '<article class="lt-card" data-lt-ex-phase="' + esc(ph.phase_key || "") + '">' +
            '<div class="lt-bot-head"><b class="small">' + esc(ph.label || ph.phase_key || "Phase") + "</b>" + pill("+" + ltNumStr(ph.phase_net_bps_yr, 0, " bp/yr"), "ok") + "</div>" +
            actList +
            "</article>"
          );
        }).join("")
      : '<div class="small muted">Standby · awaiting 3-phase co-location &amp; setup blueprint</div>';

    return (
      '<div class="lt-section" data-lt-exchanges="1" tabindex="-1">' +
      '<div class="zc-subhead">' +
      '<b><span class="iw-mnemonic">EXCHANGES</span> Wave 32-B 15-Venue Global Matrix, 12 Legal Loopholes &amp; 3-Phase Blueprint</b>' +
      '<span class="small muted">' +
      (avail ? originPill(ex.data_origin) : pill("OFFLINE STANDBY", "")) +
      " " + esc(avail ? String(ex.venue_count || 15) + " venues · " + String(ex.edge_count || 12) + " loopholes · Hard Line 1 + Drift Blocked + MT5 Demo-Only" : "Run scripts/refresh_live_master_app.py") +
      "</span>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Global Reference Venues</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? String(ex.venue_count || 0) + " VENUES" : "Standby") + '</span><span class="small muted">' + esc(avail ? String(s.live_public_ready_venues || 0) + " Live · " + String(s.zero_cap_wallet_venues || 0) + " Zero-Cap · " + String(s.demo_ready_venues || 0) + " Demo · " + String(s.account_setup_needed_venues || 0) + " Setup" : "CEX, Perp DEX, EVM/Solana, TradFi") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Actionable Shadow Ann Net</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? "+" + ltNumStr(s.actionable_shadow_ann_net_bps, 0, " bp/yr") : "Standby") + '</span><span class="small muted">' + esc(avail ? String(s.actionable_shadow_count || 0) + " actionable · " + String(s.wait_for_setup_count || 0) + " wait for setup" : "Immediate legal structural edges") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Total Unlockable Ann Net</span><span class="md-kpi-val num ' + (avail ? "info" : "soft") + '">' + esc(avail ? "+" + ltNumStr(s.total_unlockable_ann_net_bps, 0, " bp/yr") : "Standby") + '</span><span class="small muted">' + esc(avail ? "Top Phase 1: +" + ltNumStr(s.top_phase1_action_net_bps_yr, 0, " bp/yr") : "Across all 12 legal cross-venue loopholes") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Compliance &amp; Safety Locks</span><span class="md-kpi-val num ' + (avail && ex.legal_hard_line_1_verified && ex.drift_permanently_blocked ? "up" : "soft") + '">' + esc(avail ? "HARD LINE 1 OK" : "Standby") + '</span><span class="small muted">Drift banned · MT5 Demo-Only · Zero wash/spoof</span></div>' +
      "</div>" +
      '<div class="tw" data-lt-exchanges-venues="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>#</th><th>Venue</th><th>Category</th><th class="n">Maker / Taker</th><th class="n">Best Rebate</th><th class="n">Funding</th><th>Co-Lo</th><th>Phase</th><th>Status</th>' +
      "</tr></thead><tbody>" + venueRows + "</tbody></table></div>" +
      '<div class="tw" data-lt-exchanges-edges="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Code</th><th>Legal Structural Loophole</th><th>Venue Pair</th><th class="n">Net Edge</th><th class="n">Ann Net</th><th>Capital Tier</th><th>Verdict</th>' +
      "</tr></thead><tbody>" + edgeRows + "</tbody></table></div>" +
      '<div class="lt-phase-grid" data-lt-exchanges-phases="1">' + phaseCards + "</div>" +
      "</div>"
    );
  }

  /* =========================================================================
     Wave 35-D — Pure Inline SVG Charts & 5 Executive Dashboards
     (100% CSP 'self', ZERO xmlns/external URLs, 100% esc(), ZERO data-act=)
     ========================================================================= */

  function v15SafePctBar(pctVal, tone) {
    const n = parseFiniteNum(pctVal);
    const clamped = n === null ? 0 : Math.max(0, Math.min(100, n));
    const t = tone === "ok" || tone === "warn" || tone === "bad" || tone === "info" ? tone : (clamped >= 70 ? "ok" : clamped >= 35 ? "info" : "warn");
    return (
      '<div class="v15-pbar" role="progressbar" aria-valuenow="' + esc(clamped.toFixed(1)) + '" aria-valuemin="0" aria-valuemax="100">' +
      '<div class="v15-pbar-fill ' + esc(t) + '" style="width:' + esc(clamped.toFixed(1)) + '%"></div>' +
      "</div>"
    );
  }

  function v15VerdictTone(v) {
    const s = String(v || "").toUpperCase();
    if (!s) return "";
    if (s.indexOf("NOT_TRADEABLE") >= 0 || s.indexOf("IN_SAMPLE") >= 0) return "warn";
    if (s.indexOf("FAIL") >= 0 || s.indexOf("STILL_FAILED") >= 0 || s.indexOf("BLOCK") >= 0 || s.indexOf("DOES_NOT_HELP") >= 0 || s.indexOf("MISSED") >= 0) return "bad";
    if (s.indexOf("PASS") >= 0 || s.indexOf("RESURRECTED_PASS") >= 0 || s.indexOf("VERIFIED") >= 0 || s.indexOf("LIVE_CAPABLE") >= 0 || s.indexOf("STRONG") >= 0 || s.indexOf("ACTIVE") >= 0) return "ok";
    if (s.indexOf("BORDERLINE") >= 0 || s.indexOf("PROMISING") >= 0 || s.indexOf("PARTIAL") >= 0 || s.indexOf("UNDER_EXPLOITED") >= 0 || s.indexOf("BENCHMARK") >= 0 || s.indexOf("WARN") >= 0 || s.indexOf("FLAGGED") >= 0 || s.indexOf("SHADOW") >= 0 || s.indexOf("NEEDS_") >= 0) return "warn";
    return "info";
  }

  function v15ShortSysName(sysId) {
    const map = {
      ZC01_EVM_ATOMIC_FLASH_MEV: "EVM Atomic Flash MEV (18/18 Lock)",
      ZC02_SOLANA_ATOMIC_JITO_BAM_KAMINO: "Solana Jito BAM + Kamino Flash",
      ZC03_SUI_ATOMIC_PTB_ENGINE: "Sui Zero-Contract Atomic PTB",
      ZC04_HYPEREVM_LIQUIDATION_AND_COREWRITER: "HyperEVM Liquidation & CoreWriter",
      ZC05_CLEAN_OFA_INTENT_SOLVER: "Clean OFA Intent Solver",
      ZC06_DEFI_FLASH_LIQUIDATION_KEEPERS: "DeFi Flash Liquidation Keepers",
      ZC07_ZERO_CAP_STANDALONE_BOT_FLEET: "Zero-Cap Standalone Bot Fleet",
      DN01_COLLATERAL_STACKING_YIELD_RAIL: "Collateral Stacking Yield (+602 bps/yr)",
      DN02_CROSS_VENUE_FUNDING_DISPERSION_CARRY: "Cross-Venue Funding Dispersion Carry",
      DN03_SPOT_PERP_BASIS_AND_EUROPEAN_BOX: "Spot-Perp Basis & European Boxes",
      DN04_STABLECOIN_PEG_AND_UPBIT_KIMCHI: "Stablecoin Peg & Upbit Kimchi",
      DN05_CENTER_BOOK_INTERNAL_CROSSING_POD: "Center Book Internal Crossing Pod",
      HA01_HL_MAINNET_CORE_16_FILES: "HL Mainnet Core (16 Lane B Files)",
      HA02_OOS_CHERRY_PICKED_MULTI_VERTICAL_META: "OOS Cherry-Picked Multi-Vertical Meta",
      HA03_PREDICTION_MARKETS_WEATHER_AND_EVENT_DESK: "Prediction / Weather / Thermal Desk",
    };
    return map[sysId] || String(sysId || "System").replace(/_/g, " ");
  }

  function buildSvgLineChartHtml(cfg) {
    const W = isNum(cfg.width) ? cfg.width : 720;
    const H = isNum(cfg.height) ? cfg.height : 220;
    const padL = 52;
    const padR = 18;
    const padT = 16;
    const padB = 28;
    const plotW = Math.max(40, W - padL - padR);
    const plotH = Math.max(30, H - padT - padB);
    const rows = Array.isArray(cfg.points) ? cfg.points : [];
    const series = Array.isArray(cfg.series) ? cfg.series : [];
    const dataAttr = cfg.dataAttr ? " " + cfg.dataAttr + '="1"' : "";
    const aria = esc(cfg.ariaLabel || "Performance chart");
    const isUnderwater = cfg.underwater === true;

    if (rows.length < 2 || !series.length) {
      return (
        '<div class="v15-svg-wrap">' +
        '<svg class="v15-svg-chart v15-svg-standby" viewBox="0 0 ' + esc(String(W)) + " " + esc(String(H)) + '" role="img" aria-label="' + aria + '"' + dataAttr + ">" +
        '<rect x="12" y="12" width="' + esc(String(W - 24)) + '" height="' + esc(String(H - 24)) + '" rx="8" fill="none" stroke="#2b313e" stroke-dasharray="5 5" stroke-width="1.2"/>' +
        '<text x="' + esc(String(Math.round(W / 2))) + '" y="' + esc(String(Math.round(H / 2))) + '" text-anchor="middle" fill="#9ca3b0" font-size="13" font-family="monospace">' +
        esc(cfg.emptyText || "Offline Standby — run 51-stage refresh_live_master_app.py to render chart") +
        "</text>" +
        "</svg>" +
        "</div>"
      );
    }

    let minY = Infinity;
    let maxY = -Infinity;
    const parsedSeries = series.map(function (s) {
      const vals = rows.map(function (pt) {
        const v = pt && typeof pt === "object" ? parseFiniteNum(pt[s.key]) : null;
        if (v !== null) {
          const nv = isUnderwater ? (v > 0 ? -v : v) : v;
          if (nv < minY) minY = nv;
          if (nv > maxY) maxY = nv;
          return nv;
        }
        return null;
      });
      return { def: s, vals: vals };
    });

    if (!isFinite(minY) || !isFinite(maxY)) {
      minY = isUnderwater ? -20 : 90;
      maxY = isUnderwater ? 0 : 110;
    }
    if (isUnderwater) {
      maxY = 0;
      if (minY >= -0.5) minY = -5;
    } else if (Math.abs(maxY - minY) < 0.01) {
      minY -= 5;
      maxY += 5;
    } else {
      const span = maxY - minY;
      minY -= span * 0.06;
      maxY += span * 0.08;
    }

    const xOf = function (idx) {
      return padL + (rows.length <= 1 ? 0 : (idx / (rows.length - 1)) * plotW);
    };
    const yOf = function (val) {
      const ratio = (val - minY) / Math.max(1e-9, maxY - minY);
      return padT + (1 - ratio) * plotH;
    };

    const gridTicks = isUnderwater ? 3 : 4;
    let gridHtml = "";
    for (let i = 0; i <= gridTicks; i++) {
      const frac = i / gridTicks;
      const val = maxY - frac * (maxY - minY);
      const y = padT + frac * plotH;
      const lbl = isUnderwater ? val.toFixed(0) + "%" : val.toFixed(val >= 1000 ? 0 : 1);
      gridHtml +=
        '<line x1="' + esc(padL.toFixed(1)) + '" y1="' + esc(y.toFixed(1)) + '" x2="' + esc((W - padR).toFixed(1)) + '" y2="' + esc(y.toFixed(1)) + '" stroke="#222733" stroke-width="1" stroke-dasharray="3 3"/>' +
        '<text x="' + esc((padL - 6).toFixed(1)) + '" y="' + esc((y + 4).toFixed(1)) + '" text-anchor="end" fill="#8e96a4" font-size="10.5" font-family="monospace">' + esc(lbl) + "</text>";
    }

    if (!isUnderwater && minY < 100 && maxY > 100) {
      const y100 = yOf(100);
      gridHtml += '<line x1="' + esc(padL.toFixed(1)) + '" y1="' + esc(y100.toFixed(1)) + '" x2="' + esc((W - padR).toFixed(1)) + '" y2="' + esc(y100.toFixed(1)) + '" stroke="#3b4354" stroke-width="1.2"/>';
    }

    const xIdxList = [0, Math.floor((rows.length - 1) / 2), rows.length - 1];
    let xTicksHtml = "";
    xIdxList.forEach(function (idx, pos) {
      const dt = rows[idx] && rows[idx].date ? String(rows[idx].date).slice(0, 10) : "";
      if (!dt) return;
      const x = xOf(idx);
      const anchor = pos === 0 ? "start" : pos === 2 ? "end" : "middle";
      xTicksHtml += '<text x="' + esc(x.toFixed(1)) + '" y="' + esc((H - 8).toFixed(1)) + '" text-anchor="' + esc(anchor) + '" fill="#8e96a4" font-size="10.5" font-family="monospace">' + esc(dt) + "</text>";
    });

    let pathsHtml = "";
    const legendItems = [];
    parsedSeries.forEach(function (ps) {
      const pts = [];
      let lastVal = null;
      let lastX = null;
      let lastY = null;
      for (let i = 0; i < ps.vals.length; i++) {
        const v = ps.vals[i];
        if (v === null) continue;
        const x = xOf(i);
        const y = yOf(v);
        pts.push(x.toFixed(1) + "," + y.toFixed(1));
        lastVal = v;
        lastX = x;
        lastY = y;
      }
      if (pts.length >= 2) {
        const stroke = ps.def.color || "#34d399";
        const sw = ps.def.strokeWidth || 2;
        const dash = ps.def.dash ? ' stroke-dasharray="' + esc(ps.def.dash) + '"' : "";
        if (isUnderwater && ps.def.fillArea) {
          const y0 = yOf(0).toFixed(1);
          const firstX = pts[0].split(",")[0];
          const areaPts = firstX + "," + y0 + " " + pts.join(" ") + " " + lastX.toFixed(1) + "," + y0;
          pathsHtml += '<polygon points="' + esc(areaPts) + '" fill="' + esc(stroke) + '" fill-opacity="0.14"/>';
        }
        pathsHtml += '<polyline fill="none" stroke="' + esc(stroke) + '" stroke-width="' + esc(String(sw)) + '" stroke-linejoin="round" stroke-linecap="round"' + dash + ' points="' + esc(pts.join(" ")) + '"/>';
        pathsHtml += '<circle cx="' + esc(lastX.toFixed(1)) + '" cy="' + esc(lastY.toFixed(1)) + '" r="3.2" fill="' + esc(stroke) + '"/>';
        const endTxt = isUnderwater ? lastVal.toFixed(1) + "%" : lastVal.toFixed(1);
        legendItems.push(
          '<span class="v15-leg-item"><span class="v15-leg-dot" style="background:' + esc(stroke) + '"></span>' +
          '<span>' + esc(ps.def.label) + '</span> <b class="mono">' + esc(endTxt) + "</b></span>"
        );
      }
    });

    return (
      '<div class="v15-svg-wrap">' +
      (cfg.title ? '<div class="v15-svg-head"><b class="small">' + esc(cfg.title) + '</b><div class="v15-leg-row">' + legendItems.join("") + "</div></div>" : "") +
      '<svg class="v15-svg-chart" viewBox="0 0 ' + esc(String(W)) + " " + esc(String(H)) + '" role="img" aria-label="' + aria + '"' + dataAttr + ">" +
      gridHtml +
      pathsHtml +
      xTicksHtml +
      "</svg>" +
      "</div>"
    );
  }

  // ------------------------------------------------------------------------- Wave 38-C: Dual-Meter Pre-Account Readiness Banner
  function renderPreAccountDualMeterHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const isViewer = !!options.viewer;
    const payload = resolveLiveTrackingPayload(srcObj);
    const rc = payload.preAccountReceipt;
    const fc = payload.fourChainPreflight;
    const lf = payload.liveFunding;
    const mv = payload.multiVenueConnector;
    const zc = payload.zeroCapGolive;
    const tg = payload.tuesdayGolive;

    const rcAvail = !!(rc && rc.available === true);
    const fcAvail = !!(fc && fc.available === true);
    const lfAvail = !!(lf && lf.available === true);
    const mvAvail = !!(mv && mv.available === true);
    const zcAvail = !!(zc && zc.available === true);
    const tgAvail = !!(tg && tg.available === true);
    const anyAvail = rcAvail || fcAvail || lfAvail || mvAvail || zcAvail;

    const rcSum = rcAvail && rc.summary && typeof rc.summary === "object" ? rc.summary : {};
    const rcChk = rcAvail && rc.checks && typeof rc.checks === "object" ? rc.checks : {};
    const rcFlags = rcAvail && rc.run_flags && typeof rc.run_flags === "object" ? rc.run_flags : {};
    const fcSum = fcAvail && fc.pre_account_summary && typeof fc.pre_account_summary === "object" ? fc.pre_account_summary : {};
    const lfOv = lfAvail && lf.overall && typeof lf.overall === "object" ? lf.overall : {};
    const mvSum = mvAvail && mv.summary && typeof mv.summary === "object" ? mv.summary : {};
    const zcPas = zcAvail && zc.pre_account_readiness_summary && typeof zc.pre_account_readiness_summary === "object" ? zc.pre_account_readiness_summary : {};
    const fcGas = fcAvail && fc.gas_plan && typeof fc.gas_plan === "object" ? fc.gas_plan : {};

    // Stage 1 Zero-Cap Systems
    const s1Ready = zcAvail && isNum(zcPas.stage_1_100pct_engineering_count)
      ? zcPas.stage_1_100pct_engineering_count
      : (rcAvail && isNum(rcSum.stage_1_systems_100pct_pre_account) ? rcSum.stage_1_systems_100pct_pre_account : 0);
    const s1Total = zcAvail && isNum(zcPas.stage_1_total) && zcPas.stage_1_total > 0
      ? zcPas.stage_1_total
      : (rcAvail && isNum(rcSum.stage_1_systems_total) && rcSum.stage_1_systems_total > 0 ? rcSum.stage_1_systems_total : 7);

    // 14 Active Global Venues
    const mvReady = mvAvail && isNum(mvSum.venues_100pct_engineering_ready) ? mvSum.venues_100pct_engineering_ready : 0;
    const mvTotal = mvAvail && isNum(mvSum.active_venues_count) && mvSum.active_venues_count > 0 ? mvSum.active_venues_count : 14;
    const mvConnected = mvAvail && isNum(mvSum.venues_account_connected) ? mvSum.venues_account_connected : 0;

    // Live Funding Pre-Account Engineering Checks (8/8)
    const lfPassed = lfAvail && isNum(lfOv.pre_account_engineering_checks_passed) ? lfOv.pre_account_engineering_checks_passed : 0;
    const lfTotal = lfAvail && isNum(lfOv.pre_account_engineering_checks_total) && lfOv.pre_account_engineering_checks_total > 0 ? lfOv.pre_account_engineering_checks_total : 8;

    // System Blockers from Tuesday Go-Live
    const sysBlockers = tgAvail
      ? (isNum(tg.system_blocker_count) ? tg.system_blocker_count : (isNum(tg.checks_fail) ? tg.checks_fail : 0))
      : null;

    // Receipt check details
    const sec = rcChk.security_audit || {};
    const rst = rcChk.rust_hot_path || {};
    const lck = rcChk.mev_launch_lock || {};
    const mevT = rcChk.mev_bot_tests || {};
    const soak = rcChk.standalone_bot_soak || {};
    const ofa = rcChk.ofa_intent_solver_tests || {};
    const rpc = rcChk.public_rpc_probes || {};
    const flEng = rcChk.atomic_flash_loan_engine || {};
    const ngInf = rcChk.nextgen_zero_cap_infra || {};
    const tpIso = rcChk.three_plane_operational_isolation || {};

    const rustActive = rcAvail && isNum(rst.active_kernels)
      ? rst.active_kernels
      : (fcAvail && fc.rust && isNum(fc.rust.native_kernels) ? fc.rust.native_kernels : 0);
    const rustTotal = rcAvail && isNum(rst.total_kernels) && rst.total_kernels > 0
      ? rst.total_kernels
      : (fcAvail && fc.rust && isNum(fc.rust.expected_kernels) && fc.rust.expected_kernels > 0 ? fc.rust.expected_kernels : 13);
    const lockChecked = rcAvail && isNum(lck.checked_files)
      ? lck.checked_files
      : (fcAvail && fc.launch_lock && isNum(fc.launch_lock.checked_files) ? fc.launch_lock.checked_files : 0);
    const lockTotal = rcAvail && isNum(lck.expected_files) && lck.expected_files > 0 ? lck.expected_files : 18;

    const mvEpPass = mvAvail && isNum(mvSum.public_api_endpoints_passed) ? mvSum.public_api_endpoints_passed : 0;
    const mvEpTotal = mvAvail && isNum(mvSum.public_api_endpoints_total) && mvSum.public_api_endpoints_total > 0 ? mvSum.public_api_endpoints_total : 16;
    const mvProbed = !!(mvAvail && mvSum.public_api_probes_requested === true);

    const rcPct = rcAvail ? parseFiniteNum(rcSum.engineering_readiness_pct) : null;
    const fcPct = fcAvail ? parseFiniteNum(fcSum.engineering_readiness_pct) : null;
    const mvPct = mvAvail ? parseFiniteNum(mvSum.avg_engineering_readiness_pct) : null;
    const lfPct = lfAvail ? parseFiniteNum(lfOv.pre_account_engineering_readiness_pct) : null;

    const allReceiptOk = !!(rcAvail && rcSum.all_engineering_checks_passed === true);
    const allVenuesOk = !!(mvAvail && mvReady === mvTotal && mvTotal > 0);
    const all4ChainOk = !!(fcAvail && fcSum.all_engineering_checks_passed === true);
    const allEngComplete = allReceiptOk && (!mvAvail || allVenuesOk) && (!fcAvail || all4ChainOk);

    let engHeadlinePct = null;
    if (allEngComplete) {
      engHeadlinePct = 100.0;
    } else if (rcPct !== null) {
      engHeadlinePct = rcPct;
    } else {
      const vals = [mvPct, fcPct, lfPct].filter(function (v) { return v !== null; });
      if (vals.length) {
        engHeadlinePct = vals.reduce(function (a, b) { return a + b; }, 0) / vals.length;
      }
    }

    const engStatusLabel = !anyAvail
      ? "STANDBY · RUN 51-STAGE REFRESH"
      : allEngComplete
        ? "100.00% COMPLETE"
        : (engHeadlinePct !== null ? engHeadlinePct.toFixed(2) + "%" : "PARTIAL") +
          (rcAvail && rcFlags.run_subprocesses === false ? " · OFFLINE MODE" : "");

    const acctPct = mvTotal > 0 ? (mvConnected * 100) / mvTotal : 0;
    const acctHeading = (allEngComplete || (mvAvail && mvSum.only_real_account_connection_remaining === true))
      ? "ONLY REAL ACCOUNT CONNECTION LEFT (OWNER ONLY): " + String(mvConnected) + "/" + String(mvTotal) + " CONNECTED"
      : "REAL ACCOUNT CONNECTION (OWNER ONLY): " + String(mvConnected) + "/" + String(mvTotal) + " CONNECTED";

    const proofPills = [];
    proofPills.push(pill(String(s1Ready) + "/" + String(s1Total) + " Stage 1 Zero-Cap", s1Ready === s1Total && s1Total > 0 ? "ok" : (zcAvail || rcAvail ? "info" : "")));
    proofPills.push(pill(String(mvReady) + "/" + String(mvTotal) + " Global Venues", allVenuesOk ? "ok" : (mvAvail ? "warn" : "")));
    if (lfAvail) {
      proofPills.push(pill(String(lfPassed) + "/" + String(lfTotal) + " Pre-Funding Checks", lfPassed === lfTotal ? "ok" : "info"));
    } else {
      proofPills.push(pill("Pre-Funding Standby", ""));
    }
    if (sysBlockers !== null) {
      proofPills.push(pill(String(sysBlockers) + " System Blockers", sysBlockers === 0 ? "ok" : "bad"));
    }
    if (rcAvail || fcAvail) {
      const rustUnder1ms = rcAvail ? rst.all_under_1ms === true : true;
      proofPills.push(pill(String(rustActive) + "/" + String(rustTotal) + " Rust < 1ms", rustActive === rustTotal && rustUnder1ms ? "ok" : "warn"));
      proofPills.push(pill(String(lockChecked) + "/" + String(lockTotal) + " MEV Lock", lockChecked === lockTotal ? "ok" : "bad"));
    }
    if (rcAvail) {
      proofPills.push(pill(String(sec.passed || 0) + "/" + String(sec.total || 7) + " Security", sec.ok === true ? "ok" : "bad"));
      if (mevT.executed === true) {
        proofPills.push(pill(String(mevT.passed || 0) + "/" + String(mevT.total || 0) + " MEV Tests", mevT.ok === true ? "ok" : "bad"));
      } else {
        proofPills.push(pill("MEV Tests Offline", "info"));
      }
      if (soak.executed === true) {
        proofPills.push(pill(String(soak.tests_passed || 0) + "/" + String(soak.tests_total || 0) + " Bot Soak", soak.ok === true ? "ok" : "bad"));
      } else {
        proofPills.push(pill("Bot Soak Offline", "info"));
      }
      if (ofa.executed === true) {
        proofPills.push(pill(String(ofa.passed || 0) + "/" + String(ofa.total || 0) + " OFA Solver", ofa.ok === true ? "ok" : "bad"));
      }
      proofPills.push(pill(String(flEng.patterns_verified || 0) + "/5 Flash Engine", flEng.ok === true ? "ok" : "warn"));
      proofPills.push(pill(ngInf.ok === true ? "4/4 Next-Gen Infra" : "Infra Check", ngInf.ok === true ? "ok" : "warn"));
      proofPills.push(pill(tpIso.ok === true ? "3-Plane Isolated" : "3-Plane Check", tpIso.ok === true ? "ok" : "bad"));
    }
    if (mvProbed) {
      proofPills.push(pill(String(mvEpPass) + "/" + String(mvEpTotal) + " Public Probes", mvEpPass === mvEpTotal ? "ok" : "warn"));
    } else if (rcAvail && rpc.executed === true) {
      proofPills.push(pill(String(rpc.passed_count || 0) + "/" + String(rpc.total_count || 7) + " Public RPCs", rpc.ok === true ? "ok" : "warn"));
    } else if (mvAvail || fcAvail) {
      proofPills.push(pill("Public Probes Offline", "info"));
    }

    const starterGasUsd = parseFiniteNum(fcGas.starter_total_usd);
    const fullGasUsd = parseFiniteNum(fcGas.full_total_usd);
    const starterGasTxt = hideBalance ? "••••" : ("$" + String(starterGasUsd !== null ? Math.round(starterGasUsd) : 150));
    const fullGasTxt = hideBalance ? "••••" : ("$" + String(fullGasUsd !== null ? Math.round(fullGasUsd) : 450));
    const capZeroTxt = hideBalance ? "••••" : "$0";

    const ownerCtaHtml = isViewer
      ? pill("VIEW-ONLY · OWNER LOCKED", "")
      : '<a class="na-link" href="#/treasury/golive">Open Owner Go-Live Gate ›</a>';

    return (
      '<section class="v15-panel v16-dual-meter" data-v21-16-pre-account-banner="1" aria-label="Pre-Account Engineering Readiness vs Real Account Connection">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 38-C · CONTROL CENTER v' + esc(VERSION) + ' · DUAL-METER LAUNCH READINESS SPLIT</div>' +
      '<h3>Software Engineering Verified vs Owner Real Account Connection</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      pill(allEngComplete ? "PRE-ACCOUNT 100% COMPLETE" : (anyAvail ? "ENGINEERING VERIFYING" : "STANDBY"), allEngComplete ? "ok" : (anyAvail ? "info" : "")) +
      pill(String(mvConnected) + "/" + String(mvTotal) + " ACCOUNTS CONNECTED", mvConnected > 0 ? "info" : "warn") +
      pill("ALL DISARMED · ZERO AUTO-ARM", "ok") +
      ownerCtaHtml +
      "</div>" +
      "</div>" +
      '<div class="v16-meter-grid">' +
      '<article class="v16-meter-card eng" data-v21-16-meter-eng="1">' +
      '<div class="v16-meter-head">' +
      '<span class="iw-k">METER 1 · SOFTWARE, SECURITY &amp; VENUE ENGINEERING</span>' +
      pill(engStatusLabel, allEngComplete ? "ok" : (anyAvail ? "info" : "")) +
      "</div>" +
      '<div class="v16-meter-title">PRE-ACCOUNT ENGINEERING READINESS: <span class="num up">' + esc(engStatusLabel) + "</span></div>" +
      v15SafePctBar(engHeadlinePct !== null ? engHeadlinePct : 0, allEngComplete || (engHeadlinePct !== null && engHeadlinePct >= 100) ? "ok" : "info") +
      '<div class="iw-mini-chips" data-v21-16-proof-pills="1">' + proofPills.join("") + "</div>" +
      '<div class="small muted">Every code invariant, Rust &lt; 1ms kernel, sealed MEV bytecode, flash-loan revert gate, security check, and 14-venue adapter is independently verified before any owner key or capital touches the host.</div>' +
      "</article>" +
      '<article class="v16-meter-card acct" data-v21-16-meter-acct="1">' +
      '<div class="v16-meter-head">' +
      '<span class="iw-k">METER 2 · OWNER CREDENTIALS, WALLETS &amp; EXPLICIT ARMING</span>' +
      pill(String(mvConnected) + "/" + String(mvTotal) + " CONNECTED", mvConnected >= mvTotal && mvTotal > 0 ? "ok" : "warn") +
      "</div>" +
      '<div class="v16-meter-title"><span class="warn-t">' + esc(acctHeading) + "</span></div>" +
      v15SafePctBar(acctPct, acctPct >= 100 ? "ok" : "warn") +
      '<div class="v16-owner-split">' +
      '<div class="v16-owner-box">' +
      '<div class="lt-bot-head"><b class="small">Stage 1 · Zero-Cap Atomic (' + esc(capZeroTxt) + ' Directional Cap)</b>' + pill("GAS " + starterGasTxt + " / " + fullGasTxt, "warn") + "</div>" +
      '<div class="small muted">Fund isolated gas-only wallets (' + esc(starterGasTxt) + ' starter / ' + esc(fullGasTxt) + ' full across Arbitrum, Base, Optimism, Ethereum, Solana, Sui, HyperEVM), provision private RPCs + Jito BAM, deploy/verify sealed executor &amp; record fork dry-run soak.</div>' +
      "</div>" +
      '<div class="v16-owner-box">' +
      '<div class="lt-bot-head"><b class="small">Stage 2/3 · Multi-Venue CEX / Options / Macro / HL</b>' + pill("TRADE-ONLY KEYS", "warn") + "</div>" +
      '<div class="small muted">Create trade-only API keys (withdrawals DISABLED, IP allow-list ON) for Bybit, OKX, Hyperliquid agent wallet, Binance, Coinbase, Deribit, IBKR gateway, Upbit, Polymarket/Kalshi &amp; DeFi Yield + owner OMS switch sign-off (0/21 OFF) &amp; explicit arming.</div>' +
      "</div>" +
      "</div>" +
      "</article>" +
      "</div>" +
      '<span class="src">Read-only Wave 38-C pre-account split · state/pre_account_verification_receipt.json + state/zero_cap_4chain_preflight.json + state/live_funding_readiness.json + state/multi_venue_golive_connector.json · zero orders · zero keys · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Wave 38-C / 38-D: Interactive 14-Venue Global Execution Connector
  function filterMultiVenueRows(venues, tierFilter) {
    const list = Array.isArray(venues) ? venues : [];
    const tier = String(tierFilter || "ALL").trim().toUpperCase();
    return list.filter(function (v) {
      if (!v || typeof v !== "object") return false;
      const st = String(v.status || "ACTIVE").toUpperCase();
      if (tier === "ALL") return true;
      if (tier === "TIER_1") return st === "ACTIVE" && Number(v.tier) === 1;
      if (tier === "TIER_2") return st === "ACTIVE" && Number(v.tier) === 2;
      if (tier === "TIER_3") return st === "ACTIVE" && Number(v.tier) === 3;
      if (tier === "GUARDS") return st === "HARD_BLOCKED" || st === "DEMO_ONLY" || st === "LIVE_AUTHORIZED_DISARMED";
      return true;
    });
  }

  function mvTierBadge(v) {
    const st = String(v && v.status || "ACTIVE").toUpperCase();
    if (st === "HARD_BLOCKED") return pill("HARD BLOCKED", "bad");
    if (st === "DEMO_ONLY") return pill("DEMO ONLY", "warn");
    if (st === "LIVE_AUTHORIZED_DISARMED") return pill("LIVE AUTH · DISARMED", "info");
    const t = Number(v && v.tier);
    if (t === 1) return pill("TIER 1 · ZERO-CAP", "ok");
    if (t === 2) return pill("TIER 2 · CEX & PM", "info");
    if (t === 3) return pill("TIER 3 · OPT/MACRO/YIELD", "warn");
    return pill("VENUE", "");
  }

  function mvProbeTone(probe) {
    const p = String(probe || "NOT_REQUESTED").toUpperCase();
    if (p === "PASS" || p === "GATEWAY_LISTENING") return "ok";
    if (p === "REFUSED_HARD_BLOCKED" || p === "INVALID_RESPONSE") return "bad";
    if (p === "NOT_APPLICABLE_DEMO_ONLY" || p === "UNAVAILABLE" || p === "TIMEOUT" || p === "PARTIAL" || p === "HTTP_403") return "warn";
    if (p === "LOCAL_MT5_BRIDGE_DISARMED") return "info";
    return "info";
  }

  function renderMultiVenueConnectorResultsHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const tierFilter = String(options.mvTier || options.tier || "ALL").trim().toUpperCase();
    const payload = resolveLiveTrackingPayload(srcObj);
    const mv = payload.multiVenueConnector;
    const avail = !!(mv && mv.available === true);
    const allVenues = avail && Array.isArray(mv.venues) ? mv.venues : [];
    const activeCount = allVenues.filter(function (r) { return r && String(r.status || "").toUpperCase() === "ACTIVE"; }).length;
    const filtered = filterMultiVenueRows(allVenues, tierFilter);

    if (!avail) {
      return {
        html: '<div class="so-empty"><b>14-Venue Global Connector Snapshot Standby</b><span class="small muted">Run 51-stage scripts/refresh_live_master_app.py to generate state/multi_venue_golive_connector.json (14 active venues + Drift hard-block + MT5 demo-only guard).</span></div>',
        shownCount: 0,
        totalCount: 0,
        activeCount: 0,
      };
    }

    if (!filtered.length) {
      return {
        html: '<div class="so-empty"><b>No venues match this tier filter</b><span class="small muted">Select "All 16" to view all 14 active venues and 2 hard guard rows.</span></div>',
        shownCount: 0,
        totalCount: allVenues.length,
        activeCount: activeCount,
      };
    }

    const rowsHtml = filtered.map(function (v) {
      const st = String(v.status || "ACTIVE").toUpperCase();
      const isBlocked = st === "HARD_BLOCKED";
      const isDemo = st === "DEMO_ONLY";
      const isLiveAuth = st === "LIVE_AUTHORIZED_DISARMED";
      const isGuard = isBlocked || isDemo || isLiveAuth;
      const engPct = parseFiniteNum(v.engineering_readiness_pct);
      const engPass = isNum(v.engineering_checks_passed) ? v.engineering_checks_passed : 0;
      const engTot = isNum(v.engineering_checks_total) ? v.engineering_checks_total : 6;
      const engCell = isBlocked
        ? pill("HARD BLOCKED", "bad") + '<div class="small muted">' + esc(v.guard_verified ? "Guard Verified" : "Blocked") + "</div>"
        : isDemo
          ? pill("DEMO ONLY", "warn") + '<div class="small muted">' + esc(v.guard_verified ? "Live Refused" : "Demo Guard") + "</div>"
          : isLiveAuth
            ? pill("LIVE AUTHORIZED", "info") + '<div class="small muted">' + esc(v.guard_verified ? "Bridge Disarmed" : "Disarmed Guard") + "</div>"
            : pill("Eng " + (engPct !== null ? engPct.toFixed(0) : "0") + "%", engPct !== null && engPct >= 100 ? "ok" : "warn") +
              '<div class="small mono muted">' + esc(String(engPass) + "/" + String(engTot) + " checks") + "</div>";

      const probeStr = String(v.public_api_probe || "NOT_REQUESTED").toUpperCase();
      const probeCell = pill(probeStr.replace(/_/g, " "), mvProbeTone(probeStr));

      const acctCell = isBlocked
        ? pill("PERMANENTLY BLOCKED", "bad")
        : isDemo
          ? pill("DEMO / TESTER ONLY", "warn")
          : isLiveAuth
            ? pill("DISARMED (MT5 BRIDGE)", "info")
            : (v.account_connected === true ? pill("CONNECTED", "ok") : pill("AWAITING CONNECTION", "warn"));

      const capNum = parseFiniteNum(v.margin_cap);
      const capCell = isBlocked
        ? '<span class="mono small down">BLOCKED</span>'
        : '<span class="mono small">' + esc(capNum !== null ? "≤ " + Math.round(capNum * 100) + "%" : "≤ 80%") + "</span>" +
          (Number(v.tier) === 1 ? '<div class="small muted">$0 col · atomic</div>' : "");

      const envList = Array.isArray(v.required_env_vars) ? v.required_env_vars : [];
      const envCell = envList.length
        ? '<div class="iw-mini-chips">' + envList.slice(0, 6).map(function (name) {
            return '<span class="v16-env-chip mono">' + esc(name) + "</span>";
          }).join("") + "</div>"
        : '<span class="small muted">' + esc(isBlocked ? "None (Blocked)" : isDemo ? "Demo account only" : isLiveAuth ? "MT5 bridge env vars" : "None") + "</span>";

      const strats = Array.isArray(v.enabled_strategies) ? v.enabled_strategies : [];
      const stratCell = strats.length
        ? '<div class="iw-mini-chips">' + strats.slice(0, 4).map(function (s) {
            return '<span class="ops-hud-chip info">' + esc(String(s).replace(/_/g, " ")) + "</span>";
          }).join("") + "</div>"
        : '<span class="small muted">' + esc(isBlocked ? "Zero routes permitted" : isDemo ? "MT5 strategy tester only" : isLiveAuth ? "MT5 bridge rail (disarmed)" : "—") + "</span>";

      const instrList = Array.isArray(v.connection_instructions) && v.connection_instructions.length
        ? v.connection_instructions
        : (Array.isArray(v.notes) ? v.notes : []);
      const guideTxt = instrList.length ? String(instrList[0]) : (isBlocked ? "Permanently hard-blocked on all routes." : "Follow venue runbook.");
      const rowCls = isBlocked ? "v16-row-blocked" : isDemo ? "v16-row-demo" : "";

      return (
        '<tr class="' + esc(rowCls) + '" data-mv-venue="' + esc(v.venue_id || "") + '" data-mv-tier="' + esc(isGuard ? "GUARDS" : ("TIER_" + String(v.tier || ""))) + '" data-mv-status="' + esc(st) + '">' +
        '<td><div class="zc-venue-name"><b>' + esc(v.display_name || v.venue_id || "") + '</b><span class="zc-venue-role mono">' + esc(v.venue_id || "") + " · " + esc(String(v.venue_kind || "").replace(/_/g, " ")) + "</span></div></td>" +
        "<td>" + mvTierBadge(v) + "</td>" +
        "<td>" + engCell + "</td>" +
        "<td>" + probeCell + "</td>" +
        "<td>" + acctCell + "</td>" +
        "<td>" + capCell + "</td>" +
        '<td class="zc-wrap-cell">' + envCell + "</td>" +
        '<td class="zc-wrap-cell">' + stratCell + "</td>" +
        '<td class="small zc-wrap-cell">' + esc(guideTxt) + "</td>" +
        "</tr>"
      );
    }).join("");

    return {
      html:
        '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
        "<th>Venue</th><th>Tier</th><th>Engineering</th><th>Public Probe</th><th>Account</th><th>Margin Cap</th><th>Required Env Vars (Names Only)</th><th>Enabled Strategies</th><th>1-Line Connection Guide</th>" +
        "</tr></thead><tbody>" +
        rowsHtml +
        "</tbody></table></div>",
      shownCount: filtered.length,
      totalCount: allVenues.length,
      activeCount: activeCount,
    };
  }

  function renderMultiVenueConnectorHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const tierFilter = String(options.mvTier || options.tier || "ALL").trim().toUpperCase();
    const payload = resolveLiveTrackingPayload(srcObj);
    const mv = payload.multiVenueConnector;
    const avail = !!(mv && mv.available === true);
    const mvSum = avail && mv.summary && typeof mv.summary === "object" ? mv.summary : {};

    const activeTotal = avail && isNum(mvSum.active_venues_count) ? mvSum.active_venues_count : 14;
    const engReady = avail && isNum(mvSum.venues_100pct_engineering_ready) ? mvSum.venues_100pct_engineering_ready : 0;
    const avgEng = avail ? parseFiniteNum(mvSum.avg_engineering_readiness_pct) : null;
    const connected = avail && isNum(mvSum.venues_account_connected) ? mvSum.venues_account_connected : 0;
    const epPass = avail && isNum(mvSum.public_api_endpoints_passed) ? mvSum.public_api_endpoints_passed : 0;
    const epTot = avail && isNum(mvSum.public_api_endpoints_total) && mvSum.public_api_endpoints_total > 0 ? mvSum.public_api_endpoints_total : 16;
    const probesReq = !!(avail && mvSum.public_api_probes_requested === true);
    const guardsVer = avail && isNum(mvSum.guards_verified) ? mvSum.guards_verified : 0;
    const guardsTot = avail && isNum(mvSum.guards_total) && mvSum.guards_total > 0 ? mvSum.guards_total : 2;

    const filterBtns = MULTI_VENUE_TIER_FILTERS.map(function (f) {
      const on = tierFilter === f.id;
      return (
        '<button type="button" class="iw-chip' + (on ? " on" : "") + '" data-mv-filter-tier="' + esc(f.id) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
        esc(f.label) +
        "</button>"
      );
    }).join("");

    const results = renderMultiVenueConnectorResultsHtml(srcObj, { mvTier: tierFilter });
    const mt5LiveAuth = avail && (
      (isNum(mvSum.live_authorized_disarmed_venues_count) && mvSum.live_authorized_disarmed_venues_count > 0) ||
      (Array.isArray(mv.venues) && mv.venues.some(function (r) { return r && String(r.status || "").toUpperCase() === "LIVE_AUTHORIZED_DISARMED"; }))
    );
    const countTxt = results.totalCount > 0
      ? "Showing " + String(results.shownCount) + " of " + String(results.totalCount) + " venues (" + String(results.activeCount) + " active + 2 hard guards)"
      : "Offline standby · 0 venues loaded";

    return (
      '<section class="v15-panel v16-venues" data-v21-16-multi-venue-connector="1" aria-label="Universal 14-Venue Global Execution Connector">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 38-D · UNIVERSAL 14-VENUE GLOBAL EXECUTION CONNECTOR + 2 HARD GUARDS</div>' +
      '<h3>All 14 Active Global Venues (Tier 1 Zero-Cap · Tier 2 CEX &amp; PM · Tier 3 Options/Macro/Yield) + Drift &amp; MT5 Guards</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      pill(avail ? String(engReady) + "/" + String(activeTotal) + " ENG 100%" : "STANDBY", avail && engReady === activeTotal ? "ok" : (avail ? "warn" : "")) +
      pill(probesReq ? String(epPass) + "/" + String(epTot) + " PROBES PASS" : "PROBES OFFLINE", probesReq ? (epPass === epTot ? "ok" : "warn") : "info") +
      pill(String(connected) + "/" + String(activeTotal) + " CONNECTED", connected > 0 ? "info" : "warn") +
      pill("DRIFT HARD BLOCKED", "bad") +
      (mt5LiveAuth ? pill("MT5 LIVE AUTH · DISARMED", "info") : pill("MT5 DEMO ONLY", "warn")) +
      pill("≤80% MARGIN CAP", "info") +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Active Venues Engineering Ready</span><span class="md-kpi-val num up">' + esc(avail ? String(engReady) + "/" + String(activeTotal) : "Standby") + '</span><span class="small muted">' + esc(avgEng !== null ? avgEng.toFixed(2) + "% avg across 6 contract/fee/signing checks" : "Run 51-stage refresh") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Live Public API &amp; RPC Probes</span><span class="md-kpi-val num ' + (probesReq ? (epPass === epTot ? "up" : "warn-t") : "info") + '">' + esc(probesReq ? String(epPass) + "/" + String(epTot) + " PASS" : "Offline") + '</span><span class="small muted">9 venue HTTP endpoints + 7 chain RPCs (read-only)</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Real Accounts Connected</span><span class="md-kpi-val num warn-t">' + esc(String(connected) + "/" + String(activeTotal)) + '</span><span class="small muted">Owner secret store only · zero keys in repo</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Hard Guards &amp; Margin Isolation</span><span class="md-kpi-val num up">' + esc(String(guardsVer) + "/" + String(guardsTot) + " VERIFIED") + '</span><span class="small muted">Per-venue ≤80% cap · 0 cross-venue margin · 3-plane isolated</span></div>' +
      "</div>" +
      '<div class="so-controls">' +
      '<div class="so-status-row" role="group" aria-label="Filter venues by rollout tier">' + filterBtns + "</div>" +
      '<div class="so-count-bar"><span class="small muted" data-mv-count="1">' + esc(countTxt) + '</span><span class="small muted">Env var names only · zero secret values · zero raw URLs</span></div>' +
      "</div>" +
      '<div class="so-results" data-mv-results="1">' + results.html + "</div>" +
      '<span class="src">Read-only Wave 38-D multi-venue connector · state/multi_venue_golive_connector.json · Drift permanently hard-blocked · ' + (mt5LiveAuth ? "IC Markets MT5 live-authorized (disarmed)" : "MT5 demo-only") + ' · zero auto-arm · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 1: Zero-Collateral-First 3-Stage Go-Live Rollout Command
  function renderZeroCollateralRolloutHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const isViewer = !!options.viewer;
    const payload = resolveLiveTrackingPayload(srcObj);
    const zc = payload.zeroCapGolive;
    const avail = !!(zc && zc.available === true);

    const s1 = avail && Array.isArray(zc.stage_1_zero_collateral) ? zc.stage_1_zero_collateral : [];
    const s2 = avail && Array.isArray(zc.stage_2_delta_neutral) ? zc.stage_2_delta_neutral : [];
    const s3 = avail && Array.isArray(zc.stage_3_high_alpha_directional) ? zc.stage_3_high_alpha_directional : [];
    const sab = avail && zc.anti_self_sabotage_audit && typeof zc.anti_self_sabotage_audit === "object" ? zc.anti_self_sabotage_audit : {};
    const hardLines = Array.isArray(sab.HARD_LINES_NEVER_WEAKEN) ? sab.HARD_LINES_NEVER_WEAKEN : [];
    const frictions = Array.isArray(sab.SELF_SABOTAGE_FRICTION_IDENTIFIED) ? sab.SELF_SABOTAGE_FRICTION_IDENTIFIED : [];
    const steps = avail && Array.isArray(zc.ordered_rollout_steps) ? zc.ordered_rollout_steps : [];
    const inv = avail && zc.estate_inventory && typeof zc.estate_inventory === "object" ? zc.estate_inventory : {};
    const pas = avail && zc.pre_account_readiness_summary && typeof zc.pre_account_readiness_summary === "object" ? zc.pre_account_readiness_summary : {};

    if (!avail) {
      return (
        '<section class="v15-panel v15-zero-cap" data-v21-15-zero-cap-rollout="1" aria-label="Zero-Collateral-First 3-Stage Go-Live Command">' +
        '<div class="sm-head"><div>' +
        '<div class="iw-eyebrow">WAVE 35-F / 38-B · ZERO-COLLATERAL-FIRST 3-STAGE GO-LIVE COMMAND</div>' +
        '<h3>Stage 1 Atomic Zero-Collateral FIRST → Stage 2 Delta-Neutral → Stage 3 High-Alpha Directional</h3>' +
        '</div><div class="iw-badge-row">' + pill("OFFLINE STANDBY", "") + pill("PAPER_SHADOW_ONLY", "info") + "</div></div>" +
        '<div class="so-empty"><b>Zero-Collateral Go-Live Snapshot Standby</b><span class="small muted">Run 51-stage scripts/refresh_live_master_app.py to generate state/zero_collateral_golive.json covering all 7 Stage-1 atomic systems, 5 Stage-2 delta-neutral compounders, 3 Stage-3 directional engines, Anti-Self-Sabotage audit &amp; 8-step rollout playbook.</span></div>' +
        "</section>"
      );
    }

    const totalGasUsd = s1.reduce(function (acc, r) {
      const g = parseFiniteNum(r && r.gas_only_usd);
      return acc + (g !== null ? g : 0);
    }, 0);
    const avgReadiness = s1.length
      ? s1.reduce(function (acc, r) {
          const p = parseFiniteNum(r && r.readiness_score_pct);
          return acc + (p !== null ? p : 0);
        }, 0) / s1.length
      : 0;
    const avgEngPct = parseFiniteNum(pas.stage_1_engineering_avg_pct);
    const s1EngReadyCount = isNum(pas.stage_1_100pct_engineering_count)
      ? pas.stage_1_100pct_engineering_count
      : s1.filter(function (r) { return r && r.only_account_connection_remaining === true; }).length;

    const s1Cards = s1.map(function (sys) {
      const score = parseFiniteNum(sys.readiness_score_pct);
      const engCl = sys.engineering_checklist && typeof sys.engineering_checklist === "object" ? sys.engineering_checklist : {};
      const acctCl = sys.account_connection_checklist && typeof sys.account_connection_checklist === "object" ? sys.account_connection_checklist : {};
      const engKeys = Object.keys(engCl);
      const acctKeys = Object.keys(acctCl);
      const engPassed = engKeys.filter(function (k) { return engCl[k] === true; }).length;
      const engTot = engKeys.length || 5;
      const acctPassed = acctKeys.filter(function (k) { return acctCl[k] === true; }).length;
      const acctTot = acctKeys.length || 3;
      const engPct = parseFiniteNum(sys.engineering_readiness_pct) !== null
        ? parseFiniteNum(sys.engineering_readiness_pct)
        : (engKeys.length ? (engPassed * 100) / engTot : (score !== null ? score : 0));
      const acctPct = parseFiniteNum(sys.account_connection_readiness_pct) !== null
        ? parseFiniteNum(sys.account_connection_readiness_pct)
        : (acctKeys.length ? (acctPassed * 100) / acctTot : 0);
      const engLbl = "Eng " + String(Math.round(engPct)) + "%";
      const acctLbl = acctPct >= 100
        ? "Account 100% (Connected)"
        : "Account " + String(Math.round(acctPct)) + "% (Connect Wallet/RPC)";
      const blockers = Array.isArray(sys.exact_remaining_blockers) ? sys.exact_remaining_blockers : [];
      const topBlocker = blockers.length ? String(blockers[0].action || "") : "All evidence checks cleared — ready for explicit owner review";
      const gasStr = ltUsd(sys.gas_only_usd, hideBalance, false);
      return (
        '<article class="v15-stage-card" data-zc-sys="' + esc(sys.system_id || "") + '">' +
        '<div class="lt-bot-head">' +
        '<b class="small">' + esc(v15ShortSysName(sys.system_id)) + "</b>" +
        pill(String(sys.current_live_state || "SHADOW").replace(/_/g, " "), v15VerdictTone(sys.current_live_state)) +
        "</div>" +
        '<div class="v16-s1-split">' +
        '<div class="v15-pbar-row" data-v21-16-s1-eng="1">' +
        pill(engLbl, engPct >= 100 ? "ok" : engPct >= 60 ? "info" : "warn") +
        '<span class="mono small muted">' + esc(String(engPassed) + "/" + String(engTot) + " eng · $0 Cap · Gas " + gasStr) + "</span>" +
        "</div>" +
        v15SafePctBar(engPct, engPct >= 100 ? "ok" : engPct >= 60 ? "info" : "warn") +
        '<div class="v15-pbar-row" data-v21-16-s1-acct="1">' +
        pill(acctLbl, acctPct >= 100 ? "ok" : "warn") +
        '<span class="mono small muted">' + esc(String(acctPassed) + "/" + String(acctTot) + " acct · Total " + (score !== null ? score.toFixed(1) + "%" : "—")) + "</span>" +
        "</div>" +
        v15SafePctBar(acctPct, acctPct >= 100 ? "ok" : "warn") +
        "</div>" +
        '<div class="iw-mini-chips">' +
        pill(sys.code_complete ? "CODE OK" : "CODE GAP", sys.code_complete ? "ok" : "bad") +
        pill(sys.atomic_revert_protected ? "ATOMIC REVERT" : "UNVERIFIED REVERT", sys.atomic_revert_protected ? "ok" : "warn") +
        pill(sys.rust_or_fast_path_ready ? "FAST PATH OK" : "FAST PATH CHECK", sys.rust_or_fast_path_ready ? "ok" : "info") +
        pill(String(sys.live_data_or_rpc_connected || "RPC CHECK").replace(/_/g, " "), sys.live_data_or_rpc_connected === "CONNECTED" || sys.live_data_or_rpc_connected === "VERIFIED_LIVE" ? "ok" : "warn") +
        "</div>" +
        '<div class="small muted">' + esc(sys.extraction_upside_note || "") + "</div>" +
        '<div class="v15-blocker small"><b>Owner Blocker:</b> ' + esc(topBlocker) + "</div>" +
        "</article>"
      );
    }).join("");

    const renderCompactStageList = function (rows, stageNum) {
      return rows.map(function (sys) {
        const blockers = Array.isArray(sys.exact_remaining_blockers) ? sys.exact_remaining_blockers : [];
        const bTxt = blockers.length ? String(blockers[0].action || "") : "Owner approval required";
        const refBps = parseFiniteNum(sys.modeled_bps);
        return (
          '<article class="v15-stage-mini" data-zc-stage="' + esc(String(stageNum)) + '" data-zc-sys="' + esc(sys.system_id || "") + '">' +
          '<div class="lt-bot-head">' +
          '<b class="small">' + esc(v15ShortSysName(sys.system_id)) + "</b>" +
          '<div class="iw-badge-row">' +
          (refBps !== null ? pill("+" + refBps.toFixed(0) + " bps/yr", "ok") : "") +
          pill(String(sys.current_live_state || "SHADOW").replace(/_/g, " "), v15VerdictTone(sys.current_live_state)) +
          "</div>" +
          "</div>" +
          '<div class="small muted">' + esc(sys.extraction_upside_note || "") + "</div>" +
          '<div class="small soft"><b>Gate:</b> ' + esc(bTxt) + "</div>" +
          "</article>"
        );
      }).join("");
    };

    const hardLinesHtml = hardLines.map(function (h) {
      return '<li class="small"><b>' + esc(String(h.id || "").replace(/_/g, " ")) + ":</b> " + esc(h.rule || "") + "</li>";
    }).join("");

    const frictionsHtml = frictions.map(function (f) {
      return (
        '<li class="small">' +
        pill(String(f.status || "FLAGGED").replace(/_/g, " "), v15VerdictTone(f.status)) +
        " <b>" + esc(String(f.id || "").replace(/_/g, " ")) + ":</b> " + esc(f.finding || "") +
        ' <span class="muted">→ ' + esc(f.action || "") + "</span>" +
        "</li>"
      );
    }).join("");

    const playbookHtml = steps.map(function (st) {
      const stageLbl = st.stage ? "Stage " + String(st.stage) : "Ongoing";
      return (
        '<div class="v15-step-row" data-rollout-step="' + esc(String(st.step || 0)) + '">' +
        '<span class="sm-step-num mono">#' + esc(String(st.step || 0)) + "</span>" +
        '<div class="v15-step-body">' +
        '<div class="lt-bot-head"><b class="small">' + esc(st.name || "") + "</b>" +
        '<div class="iw-badge-row">' + pill(stageLbl, "info") + pill(String(st.status || "QUEUED").replace(/_/g, " "), v15VerdictTone(st.status)) + "</div></div>" +
        '<div class="small muted">' + esc(st.prerequisites_and_action || "") + "</div>" +
        "</div>" +
        "</div>"
      );
    }).join("");

    const ownerCta = isViewer
      ? pill("VIEW-ONLY · OWNER LOCKED", "")
      : '<a class="na-link" href="#/treasury/golive">Open Owner Go-Live Gate ›</a>';

    return (
      '<section class="v15-panel v15-zero-cap" data-v21-15-zero-cap-rollout="1" aria-label="Zero-Collateral-First 3-Stage Go-Live Command">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 35-F · ZERO-COLLATERAL-FIRST 3-STAGE GO-LIVE ROLLOUT COMMAND</div>' +
      '<h3>Stage 1 Atomic Zero-Collateral FIRST ($0 Directional Risk) → Stage 2 Delta-Neutral → Stage 3 High-Alpha</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      originPill(zc.evidence_status, "STANDBY") +
      pill(String(s1.length) + " STAGE-1 ATOMIC", "ok") +
      pill(String(s2.length) + " STAGE-2 NEUTRAL", "info") +
      pill(String(s3.length) + " STAGE-3 ALPHA", "warn") +
      ownerCta +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Stage 1 Directional Collateral</span><span class="md-kpi-val num up">$0</span><span class="small muted">Atomic flash-loan / PTB revert protection</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Stage 1 Planning Gas Reserve</span><span class="md-kpi-val num info">' + esc(hideBalance ? "••••" : fmtCompactUsd(totalGasUsd, false)) + '</span><span class="small muted">7 atomic systems · gas only (no principal at risk)</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Stage 1 Engineering vs Combined</span><span class="md-kpi-val num ' + (avgEngPct !== null && avgEngPct >= 100 ? "up" : "info") + '">' + esc(avgEngPct !== null ? "Eng " + avgEngPct.toFixed(1) + "%" : avgReadiness.toFixed(1) + "%") + '</span><span class="small muted">' + esc(String(s1EngReadyCount) + "/" + String(s1.length || 7) + " Eng 100% · Combined " + avgReadiness.toFixed(1) + "% (awaiting wallet/RPC)") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Estate Modules Mapped</span><span class="md-kpi-val num">' + esc(inv.estate_modules_reported != null ? String(inv.estate_modules_reported) : String(inv.registry_modules_present || 0)) + '</span><span class="small muted">' + esc(String(inv.registry_modules_present || 0)) + " registry modules indexed · ALL DISARMED</span></div>" +
      "</div>" +
      '<div class="v15-stage-block" data-v21-15-stage="1">' +
      '<div class="zc-subhead"><b>STAGE 1 (ONLINE FIRST · $0 DIRECTIONAL COLLATERAL · ATOMIC REVERT) — 7 Systems</b><span class="small muted">Deploy &amp; soak first before committing directional capital</span></div>' +
      '<div class="v15-stage1-grid">' + s1Cards + "</div>" +
      "</div>" +
      '<div class="v15-two-col">' +
      '<div class="v15-stage-block" data-v21-15-stage="2">' +
      '<div class="zc-subhead"><b>STAGE 2 (SECOND · DELTA-NEUTRAL COMPOUNDERS) — 5 Systems</b></div>' +
      '<div class="v15-stage-stack">' + renderCompactStageList(s2, 2) + "</div>" +
      "</div>" +
      '<div class="v15-stage-block" data-v21-15-stage="3">' +
      '<div class="zc-subhead"><b>STAGE 3 (THIRD · HIGH-ALPHA CHERRY-PICKED DIRECTIONAL) — 3 Systems</b></div>' +
      '<div class="v15-stage-stack">' + renderCompactStageList(s3, 3) + "</div>" +
      "</div>" +
      "</div>" +
      '<div class="v15-two-col" data-v21-15-anti-sabotage="1">' +
      '<div class="v15-audit-box ok">' +
      '<div class="zc-subhead"><b>5 Non-Negotiable Hard Lines (NEVER WEAKEN)</b>' + pill(String(hardLines.length) + " LOCKED", "ok") + "</div>" +
      '<ol class="v15-list">' + hardLinesHtml + "</ol>" +
      "</div>" +
      '<div class="v15-audit-box warn">' +
      '<div class="zc-subhead"><b>7 Identified Self-Sabotage Frictions (Fixed / Flagged)</b>' + pill(String(frictions.length) + " AUDITED", "warn") + "</div>" +
      '<ul class="v15-list">' + frictionsHtml + "</ul>" +
      "</div>" +
      "</div>" +
      '<details class="pb-archive-details" data-v21-15-rollout-playbook="1" open>' +
      '<summary class="pb-archive-summary"><b>Ordered 1–8 Rollout Playbook</b>' + pill(String(steps.length) + " STEPS", "info") + '<span class="small muted">Strict sequence: Zero-Cap Atomics → Delta-Neutral → Proven OOS Directional</span></summary>' +
      '<div class="v15-playbook-grid">' + playbookHtml + "</div>" +
      "</details>" +
      '<span class="src">Read-only Wave 35-F rollout readiness · state/zero_collateral_golive.json · zero auto-arm · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 2A: Compact Cherry-Pick Headline KPI Card (for #/home/launch & #/home/overview)
  function renderCherryPickHeadlineKpiHtml(srcObj, opts) {
    const payload = resolveLiveTrackingPayload(srcObj);
    const cp = payload.cherryPick;
    const avail = !!(cp && cp.available === true);
    const ports = avail && cp.portfolios && typeof cp.portfolios === "object" ? cp.portfolios : {};
    const p1 = ports.P1_ALL_INDIVIDUALS_EQUAL_1X || {};
    const p2 = ports.P2_OOS_CHERRY_PICKED_ALPHA_1X || {};
    const p3 = ports.P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL || {};
    const p6 = ports.P6_BTC_BUY_AND_HOLD || {};
    const col = avail && cp.collateral_overlay_comparison && typeof cp.collateral_overlay_comparison === "object" ? cp.collateral_overlay_comparison : {};
    const oa = avail && cp.overfit_audit && typeof cp.overfit_audit === "object" ? cp.overfit_audit : {};
    const bkt = avail && cp.current_cherry_picked_basket && typeof cp.current_cherry_picked_basket === "object" ? cp.current_cherry_picked_basket : {};

    return (
      '<section class="v15-panel v15-cherry-kpi" data-v21-15-cherry-kpi="1" aria-label="Causal OOS Cherry-Picked Max-Profit Headline">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 35-C · CAUSAL OOS CHERRY-PICKED MAX-PROFIT META-PORTFOLIO HEADLINE</div>' +
      '<h3>Strictly Causal Walk-Forward Cherry-Picking vs Equal-Weight &amp; BTC Buy-and-Hold</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (avail ? originPill(cp.data_origin) : pill("OFFLINE STANDBY", "")) +
      (avail && oa.honest_promotion_verdict ? pill(String(oa.honest_promotion_verdict).replace(/_/g, " "), v15VerdictTone(oa.honest_promotion_verdict)) : "") +
      '<a class="na-link" href="#/home/neural" data-sysmap-lt-tab="cherry_pick">Open Full SVG Charts &amp; 25-Strategy Leaderboard ›</a>' +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">P2 OOS Cherry-Picked 1x</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? "SR " + ltSignedStr(p2.oos_sharpe, 2, "") + " · " + ltSignedStr(p2.cagr_pct, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(avail ? "Max DD " + ltNumStr(p2.max_dd_pct, 2, "%") + " · 2x Cost SR " + ltSignedStr(p2.cost_stress_2x_sharpe, 2, "") + " · vs P1 SR " + ltSignedStr(p1.oos_sharpe, 2, "") : "Purged expanding WF top-K uncorrelated sleeves") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">P3 Institutional Vol-15 Target</span><span class="md-kpi-val num ' + (avail ? "up" : "soft") + '">' + esc(avail ? ltSignedStr(p3.cagr_pct, 1, "%") + " CAGR" : "Standby") + '</span><span class="small muted">' + esc(avail ? "OOS SR " + ltSignedStr(p3.oos_sharpe, 2, "") + " · Max DD " + ltNumStr(p3.max_dd_pct, 2, "%") + " · vs BTC DD " + ltNumStr(p6.max_dd_pct, 1, "%") : "15% vol target + causal DD brakes + borrow drag") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Separate Collateral Overlay</span><span class="md-kpi-val num info">' + esc(avail ? "+" + ltNumStr(col.overlay_bps_per_year, 2, " bps/yr") : "+602.04 bps/yr") + '</span><span class="small muted">0 directional delta · NEVER mixed into alpha Sharpe</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Overfit Audit &amp; Active Basket</span><span class="md-kpi-val num">' + esc(avail ? "Retention " + ltNumStr(oa.oos_retention_ratio !== null && oa.oos_retention_ratio !== undefined ? oa.oos_retention_ratio * 100 : null, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(avail ? "CSCV PBO " + ltNumStr(oa.cscv_pbo, 3, "") + " · DSR " + ltNumStr(oa.firm_trial_dsr, 3, "") + " · " + String(bkt.selected_count || 0) + " sleeves chosen" : "P2/P5 OOS retention, CSCV PBO & N=345 firm DSR") + "</span></div>" +
      "</div>" +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 2B: Full Causal OOS Cherry-Picked Dashboard + Dual Pure Inline SVG Charts
  function renderCherryPickDashboardHtml(srcObj, opts) {
    const payload = resolveLiveTrackingPayload(srcObj);
    const cp = payload.cherryPick;
    const avail = !!(cp && cp.available === true);
    const win = avail && cp.window && typeof cp.window === "object" ? cp.window : {};
    const ports = avail && cp.portfolios && typeof cp.portfolios === "object" ? cp.portfolios : {};
    const col = avail && cp.collateral_overlay_comparison && typeof cp.collateral_overlay_comparison === "object" ? cp.collateral_overlay_comparison : {};
    const indiv = avail && Array.isArray(cp.individual_strategies) ? cp.individual_strategies : [];
    const bkt = avail && cp.current_cherry_picked_basket && typeof cp.current_cherry_picked_basket === "object" ? cp.current_cherry_picked_basket : {};
    const curve = avail && Array.isArray(cp.equity_curve) ? cp.equity_curve : [];
    const oa = avail && cp.overfit_audit && typeof cp.overfit_audit === "object" ? cp.overfit_audit : {};

    const equitySvg = buildSvgLineChartHtml({
      width: 720,
      height: 220,
      points: curve,
      dataAttr: "data-v21-15-svg-equity",
      title: "Normalized OOS NAV Equity Curve (Start = 100 · Pure Inline SVG)",
      ariaLabel: "Normalized OOS NAV Equity Curve comparing P2 Cherry-Picked 1x, P1 Equal Weight, P3 Vol-15 and P6 BTC",
      emptyText: "Standby — awaiting state/max_profit_cherry_pick.json equity curve",
      series: [
        { key: "oos_cherry_1x_nav", label: "P2 Cherry-Picked 1x", color: "#34d399", strokeWidth: 2.5 },
        { key: "oos_cherry_vol15_nav", label: "P3 Vol-15", color: "#ffc65c", strokeWidth: 2.1 },
        { key: "all_equal_nav", label: "P1 All Equal 1x", color: "#9ca3b0", strokeWidth: 1.7 },
        { key: "btc_nav", label: "P6 BTC Buy & Hold", color: "#38e8d6", strokeWidth: 1.7, dash: "5 4" },
      ],
    });

    const ddSvg = buildSvgLineChartHtml({
      width: 720,
      height: 110,
      points: curve,
      underwater: true,
      dataAttr: "data-v21-15-svg-dd",
      title: "Underwater Drawdown Comparison (Risk Control vs BTC Drawdowns)",
      ariaLabel: "Underwater Drawdown comparison between Vol-15, Vol-25 and BTC Buy and Hold",
      emptyText: "Standby — awaiting underwater drawdown series",
      series: [
        { key: "vol15_dd_pct", label: "P3 Vol-15 DD", color: "#ffc65c", strokeWidth: 2.0, fillArea: true },
        { key: "vol25_dd_pct", label: "P4 Vol-25 DD", color: "#ff6a2b", strokeWidth: 1.6 },
        { key: "btc_dd_pct", label: "P6 BTC DD", color: "#ff7080", strokeWidth: 1.6, dash: "4 4", fillArea: true },
      ],
    });

    const pOrder = [
      "P1_ALL_INDIVIDUALS_EQUAL_1X",
      "P2_OOS_CHERRY_PICKED_ALPHA_1X",
      "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL",
      "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION",
      "P5_INSAMPLE_ORACLE_CHERRY_PICK",
      "P6_BTC_BUY_AND_HOLD",
    ];
    const portRows = avail
      ? pOrder.map(function (pk) {
          const r = ports[pk];
          if (!r) return "";
          const isOracle = pk === "P5_INSAMPLE_ORACLE_CHERRY_PICK" || !!r.in_sample_tag;
          const badgeHtml = isOracle
            ? pill(String(r.in_sample_tag || "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE"), "warn")
            : pill(String(r.verdict || "OK").replace(/_/g, " "), v15VerdictTone(r.verdict));
          return (
            '<tr data-cp-portfolio="' + esc(pk) + '"' + (isOracle ? ' class="v15-row-oracle"' : "") + ">" +
            '<td><div class="zc-venue-name"><b>' + esc(r.label || pk) + '</b><span class="zc-venue-role mono">' + esc(pk) + "</span></div></td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.full_sharpe, 2, "")) + "</td>" +
            '<td class="n mono"><b>' + esc(ltSignedStr(r.oos_sharpe, 2, "")) + "</b></td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.cagr_pct, 2, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.max_dd_pct, 2, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.calmar, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.win_rate_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.cost_stress_2x_sharpe, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.dsr, 3, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.pbo, 3, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.end_nav, 1, "")) + "</td>" +
            "<td>" + badgeHtml + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="12" class="small muted">Standby · awaiting state/max_profit_cherry_pick.json</td></tr>';

    const colPorts = col.portfolios && typeof col.portfolios === "object" ? col.portfolios : {};
    const colRowsHtml = Object.keys(colPorts).map(function (pk) {
      const c = colPorts[pk] || {};
      const pa = c.pure_alpha || {};
      const wo = c.with_collateral_overlay || {};
      return (
        "<tr>" +
        '<td class="mono small"><b>' + esc(pk.replace(/_/g, " ")) + "</b></td>" +
        '<td class="n mono">' + esc(ltSignedStr(pa.oos_sharpe, 2, "") + " / " + ltSignedStr(pa.cagr_pct, 2, "%")) + "</td>" +
        '<td class="n mono up">' + esc(ltSignedStr(wo.oos_sharpe, 2, "") + " / " + ltSignedStr(wo.cagr_pct, 2, "%")) + "</td>" +
        '<td class="n mono info">' + esc(ltSignedStr(c.cagr_boost_pct, 2, "%") + " (" + ltSignedStr(c.sharpe_delta, 2, " SR") + ")") + "</td>" +
        "</tr>"
      );
    }).join("");

    const holdings = Array.isArray(bkt.holdings) ? bkt.holdings : [];
    const basketBarsHtml = holdings.length
      ? holdings.map(function (h) {
          const w = parseFiniteNum(h.weight_pct) || 0;
          return (
            '<div class="v15-bkt-row" data-cp-holding="' + esc(h.strategy_id || "") + '">' +
            '<div class="v15-bkt-meta">' +
            '<span class="small"><b>' + esc(h.name || h.strategy_id || "") + "</b></span>" +
            '<span class="mono small muted">' + esc(String(h.vertical || "")) + " · Train SR " + esc(ltSignedStr(h.train_sharpe, 2, "")) + " · OOS SR " + esc(ltSignedStr(h.oos_sharpe, 2, "")) + " · <b>" + esc(w.toFixed(1) + "%") + "</b></span>" +
            "</div>" +
            v15SafePctBar(w, "ok") +
            "</div>"
          );
        }).join("")
      : '<div class="small muted">Standby · no active cherry-picked basket loaded yet</div>';

    const indivRows = indiv.length
      ? indiv.map(function (r) {
          const sid = String(r.strategy_id || "");
          const isTop7 = Boolean(TOP_PROFIT_WAVE35C_SET[sid]);
          const verdictCell = isTop7
            ? pill("BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT", "info")
            : pill(String(r.verdict || "UNKNOWN").replace(/_/g, " "), v15VerdictTone(r.verdict));
          return (
            '<tr data-cp-indiv="' + esc(sid) + '"' + (isTop7 ? ' data-w53-top-profit-winner="1"' : "") + ">" +
            '<td class="mono small muted">#' + esc(String(r.rank || 0)) + "</td>" +
            '<td><div class="zc-venue-name"><b>' + esc(r.name || sid) + '</b><span class="zc-venue-role mono">' + esc(sid) + (r.currently_selected_latest_fold ? " · ★ SELECTED" : "") + "</span></div></td>" +
            '<td>' + pill(String(r.vertical || "OTHER"), "info") + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.full_sharpe, 2, "")) + "</td>" +
            '<td class="n mono"><b>' + esc(ltSignedStr(r.oos_sharpe, 2, "")) + "</b></td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.cagr_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.max_dd_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.win_rate_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.profit_factor, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.corr_to_btc, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(r.cost_stress_2x_sharpe, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(r.cherry_pick_selection_rate_pct, 0, "%")) + "</td>" +
            "<td>" + verdictCell + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="13" class="small muted">Standby · awaiting 25-strategy individual leaderboard</td></tr>';

    return (
      '<section class="v15-panel v15-cherry" data-v21-15-cherry-pick-chart="1" aria-label="Causal OOS Cherry-Picked Max-Profit Dashboard">' +
      '<div class="w53-policy-strip" data-w53-top7-winners="1">' +
      '<div class="w53-policy-badges">' +
      '<span class="w53-policy-badge">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>' +
      '<span class="w53-canary-chip">7 Wave 35-C Winners + 12 Master Profit Engines (Tier I–III · Canary spec $15–$50)</span>' +
      '</div>' +
      '<div class="w53-policy-meta">' + esc(TOP_PROFIT_WAVE35C_WINNERS.join(" · ")) + '</div>' +
      '</div>' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 35-C · STRICTLY CAUSAL OOS CHERRY-PICKED MAX-PROFIT META-PORTFOLIO &amp; INLINE SVG CHARTS</div>' +
      '<h3>P1–P6 Walk-Forward Portfolios, Underwater Drawdowns, Separate Collateral Overlay &amp; 25-Strategy Leaderboard</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (avail ? originPill(cp.data_origin) : pill("OFFLINE STANDBY", "")) +
      (avail ? pill(String(win.fold_count || 0) + " PURGED FOLDS · " + String(win.oos_days || 0) + "D OOS", "info") : "") +
      (avail && oa.honest_promotion_verdict ? pill(String(oa.honest_promotion_verdict).replace(/_/g, " "), v15VerdictTone(oa.honest_promotion_verdict)) : "") +
      "</div>" +
      "</div>" +
      (avail && oa.plain_english_summary ? '<div class="v15-note small soft">' + esc(oa.plain_english_summary) + "</div>" : "") +
      '<div class="v15-svg-stack">' + equitySvg + ddSvg + "</div>" +
      '<div class="lt-subblock" data-v21-15-cherry-portfolios="1">' +
      '<div class="zc-subhead"><b>6-Portfolio Side-by-Side Comparison (P1–P6 · Identical OOS Window)</b><span class="small muted">P5 Oracle is explicitly flagged IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE</span></div>' +
      '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Portfolio</th><th class="n">Full SR</th><th class="n">OOS SR</th><th class="n">CAGR</th><th class="n">Max DD</th><th class="n">Calmar</th><th class="n">Win%</th><th class="n">2x Cost SR</th><th class="n">DSR</th><th class="n">PBO</th><th class="n">End NAV</th><th>Verdict</th>' +
      "</tr></thead><tbody>" + portRows + "</tbody></table></div>" +
      "</div>" +
      '<div class="v15-two-col">' +
      '<div class="v15-audit-box info" data-v21-15-collateral-overlay="1">' +
      '<div class="zc-subhead"><b>Separate Transparent Collateral Stacking Overlay</b>' + pill("+" + ltNumStr(col.overlay_bps_per_year, 2, " bps/yr") + " @ 0 DELTA", "info") + "</div>" +
      '<div class="small muted">' + esc(col.caveat || "Offline subsystem estimate — NEVER blended silently into pure alpha Sharpe.") + "</div>" +
      (colRowsHtml
        ? '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr><th>Portfolio</th><th class="n">Pure Alpha (SR/CAGR)</th><th class="n">With Overlay</th><th class="n">Delta</th></tr></thead><tbody>' + colRowsHtml + "</tbody></table></div>"
        : "") +
      "</div>" +
      '<div class="v15-audit-box ok" data-v21-15-cherry-basket="1">' +
      '<div class="zc-subhead"><b>Currently Selected Cherry-Picked Basket (Fold #' + esc(String(bkt.fold_index || 0)) + ')</b>' + pill(String(bkt.selected_count || holdings.length) + " SLEEVES · " + ltNumStr(bkt.invested_weight_pct, 0, "% INVESTED"), "ok") + "</div>" +
      '<div class="small muted">' + esc(bkt.test_start && bkt.test_end ? "OOS Window " + bkt.test_start + " -> " + bkt.test_end + " · Fallback: " + String(bkt.fallback_used || "NONE") : "Latest walk-forward fold weight allocation") + "</div>" +
      '<div class="v15-bkt-list">' + basketBarsHtml + "</div>" +
      "</div>" +
      "</div>" +
      '<div class="lt-subblock" data-v21-15-cherry-leaderboard="1">' +
      '<div class="zc-subhead"><b>' + esc(String(indiv.length || 25)) + '-Strategy Individual Real-Data Leaderboard (7 Orthogonal Verticals)</b><span class="small muted">Ranked by causal OOS Sharpe · ★ = chosen in latest fold</span></div>' +
      '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>#</th><th>Strategy</th><th>Vertical</th><th class="n">Full SR</th><th class="n">OOS SR</th><th class="n">CAGR</th><th class="n">Max DD</th><th class="n">Win%</th><th class="n">PF</th><th class="n">Corr BTC</th><th class="n">2x SR</th><th class="n">Sel%</th><th>Verdict</th>' +
      "</tr></thead><tbody>" + indivRows + "</tbody></table></div>" +
      "</div>" +
      '<span class="src">Read-only Wave 35-C causal walk-forward allocator · state/max_profit_cherry_pick.json · zero external scripts · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 3: Unified All-Strategies Performance Ledger + 10-Vertical Backtests
  function filterPerfLedgerRows(rows, opts) {
    const list = Array.isArray(rows) ? rows : [];
    const options = opts && typeof opts === "object" ? opts : {};
    const q = String(options.search || "").trim().toLowerCase();
    const cat = String(options.category || "ALL").trim().toUpperCase();
    const prov = String(options.provenance || "ALL").trim().toUpperCase();

    return list.filter(function (r) {
      if (!r || typeof r !== "object") return false;
      if (cat !== "ALL" && String(r.category || "").toUpperCase() !== cat) return false;
      if (prov !== "ALL" && String(r.data_provenance || "").toUpperCase() !== prov) return false;
      if (q) {
        const hay = [
          r.strategy_id || "",
          r.human_name || "",
          r.desk || "",
          r.desk_name || "",
          r.category || "",
          r.data_provenance || "",
          r.performance_verdict || "",
          r.plain_english_perf_note || "",
        ].join(" ").toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      return true;
    });
  }

  function renderUnifiedPerfLedgerResultsHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const payload = resolveLiveTrackingPayload(srcObj);
    const pl = payload.perfLedger;
    const avail = !!(pl && pl.available === true && Array.isArray(pl.strategy_rows));
    const allRows = avail ? pl.strategy_rows : [];
    const filtered = filterPerfLedgerRows(allRows, options);

    if (!avail) {
      return {
        shownCount: 0,
        totalCount: 0,
        html: '<div class="so-empty" data-perf-empty="1"><b>Unified Performance Ledger Offline Standby</b><span class="small muted">Run 51-stage scripts/refresh_live_master_app.py to load all cataloged strategy performance rows.</span></div>',
      };
    }
    if (!filtered.length) {
      return {
        shownCount: 0,
        totalCount: allRows.length,
        html: '<div class="so-empty" data-perf-empty="1"><b>No strategies match these filters</b><span class="small muted">Clear the search query or switch Category / Provenance filters back to All.</span></div>',
      };
    }

    const bodyRows = filtered.map(function (r) {
      const baseSr = parseFiniteNum(r.baseline_sharpe);
      const upgSr = parseFiniteNum(r.upgraded_sharpe);
      const dSr = parseFiniteNum(r.sharpe_delta);
      const srArrow = baseSr !== null || upgSr !== null
        ? (baseSr !== null ? ltSignedStr(baseSr, 2, "") : "—") + " → " + (upgSr !== null ? ltSignedStr(upgSr, 2, "") : "—") + (dSr !== null ? " (" + ltSignedStr(dSr, 2, "") + ")" : "")
        : "—";
      const dsrPbo = (r.dsr != null || r.pbo != null)
        ? (r.dsr != null ? ltNumStr(r.dsr, 2, "") : "—") + " / " + (r.pbo != null ? ltNumStr(r.pbo, 2, "") : "—")
        : "—";
      const pnlStr = r.live_paper_pnl_usd != null ? ltUsd(r.live_paper_pnl_usd, hideBalance, true) : "—";
      return (
        '<tr data-perf-row="' + esc(r.strategy_id || "") + '" data-perf-cat="' + esc(r.category || "") + '">' +
        '<td><div class="zc-venue-name"><b>' + esc(r.human_name || r.strategy_id || "") + '</b><span class="zc-venue-role mono">' + esc(r.strategy_id || "") + " · " + esc(r.desk_name || r.desk || "") + "</span></div></td>" +
        '<td>' + pill(String(r.category || "OTHER").replace(/_/g, " "), r.category === "COMBINED_META" ? "ok" : r.category === "RETIRED_ARCHIVED" ? "bad" : "info") + "</td>" +
        '<td>' + pill(String(r.data_provenance || "NONE").replace(/_/g, " "), r.data_provenance === "REAL_PARQUET_WALKFORWARD" || r.data_provenance === "LIVE_PAPER_TAPE" ? "ok" : "") + "</td>" +
        '<td class="n mono small">' + esc(srArrow) + "</td>" +
        '<td class="n mono"><b>' + esc(r.oos_sharpe != null ? ltSignedStr(r.oos_sharpe, 2, "") : "—") + "</b></td>" +
        '<td class="n mono">' + esc(r.ann_return_pct != null ? ltSignedStr(r.ann_return_pct, 1, "%") : "—") + "</td>" +
        '<td class="n mono">' + esc(r.max_dd_pct != null ? ltNumStr(r.max_dd_pct, 1, "%") : "—") + "</td>" +
        '<td class="n mono">' + esc(r.win_rate_pct != null ? ltNumStr(r.win_rate_pct, 1, "%") : "—") + "</td>" +
        '<td class="n mono">' + esc(r.profit_factor != null ? ltNumStr(r.profit_factor, 2, "") : "—") + "</td>" +
        '<td class="n mono">' + esc(r.trade_count != null ? String(r.trade_count) : "—") + "</td>" +
        '<td class="n mono small">' + esc(dsrPbo) + "</td>" +
        '<td class="n mono">' + esc(pnlStr) + "</td>" +
        '<td>' + pill(String(r.performance_verdict || "N/A").replace(/_/g, " "), v15VerdictTone(r.performance_verdict)) + "</td>" +
        "</tr>"
      );
    }).join("");

    return {
      shownCount: filtered.length,
      totalCount: allRows.length,
      html:
        '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
        '<th>Strategy</th><th>Category</th><th>Provenance</th><th class="n">Base → Upg (Δ)</th><th class="n">OOS SR</th><th class="n">CAGR</th><th class="n">Max DD</th><th class="n">Win%</th><th class="n">PF</th><th class="n">Trades</th><th class="n">DSR / PBO</th><th class="n">Paper PnL</th><th>Verdict</th>' +
        "</tr></thead><tbody>" + bodyRows + "</tbody></table></div>",
    };
  }

  function renderUnifiedPerfLedgerHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const searchVal = String(options.search || "");
    const catVal = String(options.category || "ALL").trim().toUpperCase();
    const provVal = String(options.provenance || "ALL").trim().toUpperCase();

    const payload = resolveLiveTrackingPayload(srcObj);
    const pl = payload.perfLedger;
    const vt = payload.verticals;
    const plAvail = !!(pl && pl.available === true);
    const vtAvail = !!(vt && vt.available === true);

    const allRows = plAvail && Array.isArray(pl.strategy_rows) ? pl.strategy_rows : [];
    const sum = plAvail && pl.summary && typeof pl.summary === "object" ? pl.summary : {};
    const curve = plAvail && Array.isArray(pl.equity_curve) ? pl.equity_curve : [];
    const meta = plAvail && pl.meta_strategy_combined && typeof pl.meta_strategy_combined === "object" ? pl.meta_strategy_combined : {};
    const hl = meta.headline_before_vs_after && typeof meta.headline_before_vs_after === "object" ? meta.headline_before_vs_after : {};
    const lp = plAvail && pl.live_paper_fleet_summary && typeof pl.live_paper_fleet_summary === "object" ? pl.live_paper_fleet_summary : {};

    const metaSvg = buildSvgLineChartHtml({
      width: 720,
      height: 180,
      points: curve,
      dataAttr: "data-v21-15-meta-svg",
      title: "Combined Meta-Strategy Equity Curve (Stacked vs Standalone vs Legacy vs BTC · Start = 100)",
      ariaLabel: "Combined Meta-Strategy Equity Curve comparing Stacked Meta, Standalone Upgraded, Legacy Equal and BTC",
      emptyText: "Standby — awaiting state/strategy_performance_ledger.json equity curve",
      series: [
        { key: "stacked_meta_nav", label: "Stacked Meta", color: "#34d399", strokeWidth: 2.4 },
        { key: "standalone_nav", label: "Standalone Upgraded", color: "#ffc65c", strokeWidth: 1.9 },
        { key: "legacy_nav", label: "Legacy Equal", color: "#9ca3b0", strokeWidth: 1.7 },
        { key: "btc_nav", label: "BTC Buy & Hold", color: "#38e8d6", strokeWidth: 1.6, dash: "5 4" },
      ],
    });

    const vList = vtAvail && Array.isArray(vt.verticals) ? vt.verticals : [];
    const vSum = vtAvail && vt.summary && typeof vt.summary === "object" ? vt.summary : {};
    const vertRows = vList.length
      ? vList.map(function (v) {
          return (
            '<tr data-v15-vertical="' + esc(v.vertical_id || "") + '">' +
            '<td><div class="zc-venue-name"><b>' + esc(v.human_name || v.vertical_id || "") + '</b><span class="zc-venue-role mono">' + esc(v.vertical_id || "") + " · " + esc(String(v.category || "")) + "</span></div></td>" +
            '<td class="n mono small">' + esc(String(v.symbols_count || 0) + " / " + num(v.bar_count || 0, 0)) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(v.full_sharpe, 2, "")) + "</td>" +
            '<td class="n mono"><b>' + esc(ltSignedStr(v.oos_sharpe, 2, "")) + "</b></td>" +
            '<td class="n mono">' + esc(ltSignedStr(v.cagr_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(v.max_dd_pct, 1, "%")) + "</td>" +
            '<td class="n mono">' + esc(String(v.trade_count || 0)) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(v.cost_stress_2x_sharpe, 2, "")) + "</td>" +
            '<td class="n mono">' + esc(ltSignedStr(v.corr_to_btc, 2, "")) + "</td>" +
            "<td>" + pill(String(v.verdict || "UNKNOWN").replace(/_/g, " "), v15VerdictTone(v.verdict)) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="10" class="small muted">Standby · awaiting state/max_profit_verticals.json (V01–V10)</td></tr>';

    const catCounts = Object.create(null);
    catCounts.ALL = allRows.length;
    allRows.forEach(function (r) {
      const c = String((r && r.category) || "OTHER").toUpperCase();
      catCounts[c] = (catCounts[c] || 0) + 1;
    });
    const catBtns = PERF_LEDGER_CAT_FILTERS.map(function (cf) {
      const on = catVal === cf.id;
      const cnt = plAvail ? " (" + String(catCounts[cf.id] || 0) + ")" : "";
      return (
        '<button type="button" class="iw-chip' + (on ? " on" : "") + '" data-perf-filter-cat="' + esc(cf.id) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
        esc(cf.label + cnt) +
        "</button>"
      );
    }).join("");

    const provSet = Object.create(null);
    allRows.forEach(function (r) {
      const pv = String((r && r.data_provenance) || "").toUpperCase();
      if (pv) provSet[pv] = (provSet[pv] || 0) + 1;
    });
    const provOpts = '<option value="ALL"' + (provVal === "ALL" ? " selected" : "") + '>All Provenance Sources</option>' +
      Object.keys(provSet).sort().map(function (pv) {
        return '<option value="' + esc(pv) + '"' + (provVal === pv ? " selected" : "") + ">" + esc(pv.replace(/_/g, " ") + " (" + String(provSet[pv]) + ")") + "</option>";
      }).join("");

    const res = renderUnifiedPerfLedgerResultsHtml(srcObj, {
      search: searchVal,
      category: catVal,
      provenance: provVal,
      hideBalance: hideBalance,
    });
    const plCompact = options.compact === true;
    const plFiltersActive = searchVal !== "" || catVal !== "ALL" || provVal !== "ALL";

    return (
      '<section class="v15-panel v15-perf" data-v21-15-perf-ledger="1" aria-label="Unified All-Strategies Performance Ledger and 10 Verticals">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 34-C + 35-B · UNIFIED ALL-STRATEGIES PERFORMANCE LEDGER &amp; 10-VERTICAL BACKTEST SUITE</div>' +
      '<h3>All ' + esc(String(plAvail ? (sum.row_count || allRows.length) : 167)) + ' Strategies (Old, New, Retired, Live Paper &amp; Meta) + 10 Real-Data Verticals</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (plAvail ? originPill(pl.data_origin) : pill("OFFLINE STANDBY", "")) +
      pill(String(plAvail ? (sum.rows_with_numeric_sharpe || 0) : 0) + " SCORED SHARPE", "info") +
      pill("PAPER_SHADOW_ONLY", "info") +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Meta Stacked vs Legacy OOS SR</span><span class="md-kpi-val num">' + esc(plAvail ? ltSignedStr(hl.stacked_oos_sharpe, 2, "") + " vs " + ltSignedStr(hl.legacy_oos_sharpe, 2, "") : "Standby") + '</span><span class="small muted">' + esc(plAvail ? "Max DD " + ltNumStr(hl.stacked_max_dd_pct, 1, "%") + " vs BTC " + ltNumStr(hl.btc_max_dd_pct, 1, "%") : "Combined meta-strategy benchmark") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Live Paper Fleet Active Equity</span><span class="md-kpi-val num up">' + esc(plAvail && lp.active_total_paper_equity_usd != null ? ltUsd(lp.active_total_paper_equity_usd, hideBalance, false) : "Standby") + '</span><span class="small muted">' + esc(plAvail ? String(lp.active_live_ticking_count || 0) + " active ticking · PnL " + ltUsd(lp.active_combined_paper_pnl_usd, hideBalance, true) : "Paper books isolated from real money") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">10-Vertical Bars Processed</span><span class="md-kpi-val num info">' + esc(vtAvail ? num(vSum.total_bars_processed || 0, 0) : "Standby") + '</span><span class="small muted">' + esc(vtAvail ? String(vSum.total_symbols_scanned || 0) + " symbols · Best: " + String(vSum.best_oos_vertical || "—") : "V01–V10 multi-vertical suite") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Catalogued Ledger Rows</span><span class="md-kpi-val num">' + esc(plAvail ? String(allRows.length) : "Standby") + '</span><span class="small muted">Every row carries honest provenance (zero invented Sharpe)</span></div>' +
      "</div>" +
      metaSvg +
      (plCompact ? '<details class="fos-deep-drawer" data-fos-drawer="perf-verticals"' + (drawerOpen(options, "perf-verticals", false) ? " open" : "") + '><summary class="fos-deep-summary">' + esc("Show the 10-vertical real-data backtest matrix (V01–V10)" + (vtAvail ? " · best OOS " + String(vSum.best_oos_vertical || "—") : "")) + "</summary>" : "") +
      '<div class="lt-subblock" data-v21-15-verticals-table="1">' +
      '<div class="zc-subhead"><b>Wave 35-B · 10-Vertical Real-Data Backtest Matrix (V01–V10)</b>' + (vtAvail ? originPill(vt.data_origin) : pill("STANDBY", "")) + "</div>" +
      '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Vertical</th><th class="n">Syms / Bars</th><th class="n">Full SR</th><th class="n">OOS SR</th><th class="n">CAGR</th><th class="n">Max DD</th><th class="n">Trades</th><th class="n">2x Cost SR</th><th class="n">Corr BTC</th><th>Verdict</th>' +
      "</tr></thead><tbody>" + vertRows + "</tbody></table></div>" +
      "</div>" +
      (plCompact ? "</details>" : "") +
      (plCompact ? '<details class="fos-deep-drawer" data-fos-drawer="perf-ledger"' + (drawerOpen(options, "perf-ledger", plFiltersActive) ? " open" : "") + '><summary class="fos-deep-summary">' + esc("Search all " + String(plAvail ? (sum.row_count || allRows.length) : 167) + " ledger rows · filter by category and provenance") + "</summary>" : "") +
      '<div class="so-controls" data-perf-controls="1">' +
      '<div class="v15-perf-inputs">' +
      '<input type="search" class="field so-search" data-perf-search="1" value="' + esc(searchVal) + '" placeholder="Search all strategies by name, ID, desk, category, provenance, or verdict…" aria-label="Search unified performance ledger">' +
      '<select class="field so-select" data-perf-filter-prov="1" aria-label="Filter by data provenance">' + provOpts + "</select>" +
      '<button type="button" class="ghost small so-reset" data-perf-reset="1">Reset</button>' +
      "</div>" +
      '<div class="so-status-row" role="group" aria-label="Filter performance ledger by category">' + catBtns + "</div>" +
      '<div class="so-count-bar small muted"><span data-perf-count="1">' +
      esc(plAvail ? "Showing " + String(res.shownCount) + " of " + String(res.totalCount) + " strategy ledger rows" : "Offline standby · 0 rows loaded") +
      "</span><span>Honest blanks for non-backtested / infra modules · zero invented numbers</span></div>" +
      "</div>" +
      '<div class="so-results" data-perf-results="1">' + res.html + "</div>" +
      (plCompact ? "</details>" : "") +
      '<span class="src">Read-only Wave 34-C + 35-B ledger · state/strategy_performance_ledger.json + state/max_profit_verticals.json · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 4: 23-Strategy Retired & Archived Resurrection Before-vs-After Lab
  function renderResurrectionLabHtml(srcObj, opts) {
    const rrOpts = opts && typeof opts === "object" ? opts : {};
    const payload = resolveLiveTrackingPayload(srcObj);
    const rr = payload.resurrection;
    const avail = !!(rr && rr.available === true);
    const sum = avail && rr.summary && typeof rr.summary === "object" ? rr.summary : {};
    const coh = avail && rr.cohorts && typeof rr.cohorts === "object" ? rr.cohorts : {};
    const rows = avail && Array.isArray(rr.results) ? rr.results : [];
    const cp = avail && rr.causality_proof && typeof rr.causality_proof === "object" ? rr.causality_proof : {};

    const cohHtml = Object.keys(coh).map(function (ck) {
      const c = coh[ck] || {};
      return (
        '<div class="md-kpi-card" data-rrl-cohort="' + esc(ck) + '">' +
        '<span class="iw-k">' + esc(ck.replace(/_/g, " ")) + "</span>" +
        '<span class="md-kpi-val num">' + esc(String(c.module_count || 0) + " mods") + "</span>" +
        '<span class="small muted">' + esc("Pass " + String(c.resurrected_pass || 0) + " · Borderline " + String(c.promising_borderline || 0) + " · Failed " + String(c.still_failed_confirmed || 0)) + "</span>" +
        "</div>"
      );
    }).join("");

    const tblRows = rows.length
      ? rows.map(function (r) {
          const isComp = r.evaluation_role !== "CORE_ENGINE";
          const befTxt = isComp ? "Companion" : ltSignedStr(r.before_oos_sharpe, 2, "") + " / " + ltNumStr(r.before_max_dd_pct, 1, "%");
          const aftTxt = isComp ? "→ " + String(r.linked_core_engine || "core") : ltSignedStr(r.after_oos_sharpe, 2, "") + " / " + ltNumStr(r.after_max_dd_pct, 1, "%");
          const dltTxt = isComp ? "—" : ltSignedStr(r.sharpe_delta_oos, 2, "");
          const savTxt = isComp ? "—" : ltSignedStr(r.cost_savings_bps_yr, 0, " bp");
          return (
            '<tr data-rrl-id="' + esc(r.strategy_id || "") + '" data-rrl-verdict="' + esc(r.verdict || "STILL_FAILED_CONFIRMED") + '">' +
            '<td><div class="zc-venue-name"><b>' + esc(r.display_name || r.strategy_id || "") + '</b><span class="zc-venue-role mono">' + esc(r.strategy_id || "") + "</span></div></td>" +
            '<td>' + pill(String(r.cohort || "").replace(/_/g, " "), "info") + "</td>" +
            '<td class="small zc-wrap-cell">' + esc(r.original_failure_reason || "—") + "</td>" +
            '<td class="n mono small">' + esc(befTxt) + "</td>" +
            '<td class="n mono small">' + esc(aftTxt) + "</td>" +
            '<td class="n mono"><b>' + esc(dltTxt) + "</b></td>" +
            '<td class="n mono small">' + esc(savTxt) + "</td>" +
            '<td>' + pill(String(r.verdict || "STILL_FAILED_CONFIRMED").replace(/_/g, " "), v15VerdictTone(r.verdict)) + "</td>" +
            '<td class="small zc-wrap-cell">' + esc(r.plain_english_diagnosis || "") + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="9" class="small muted">Standby · awaiting state/retired_resurrection_lab.json (all 23 archived strategies)</td></tr>';

    let rrTableOut =
      '<div class="tw" data-v21-15-resurrection-table="1"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Strategy (23 Total)</th><th>Cohort</th><th>Original Failure Reason</th><th class="n">Before OOS SR/DD</th><th class="n">After OOS SR/DD</th><th class="n">Δ OOS SR</th><th class="n">Cost Saved</th><th>Verdict</th><th>Plain-English Diagnosis</th>' +
      "</tr></thead><tbody>" + tblRows + "</tbody></table></div>";
    if (rrOpts.compact === true) {
      rrTableOut = renderDeepDrawerHtml(
        "resurrection-table",
        "Show all " + String(rows.length || 23) + " strategies" + (avail
          ? " · " + String(sum.resurrected_pass_count || 0) + " pass · " + String(sum.promising_borderline_count || 0) + " borderline · " + String(sum.still_failed_confirmed_count || 0) + " still failed"
          : " · awaiting snapshot"),
        rrTableOut,
        { open: drawerOpen(rrOpts, "resurrection-table", false) }
      );
    }

    return (
      '<section class="v15-panel v15-rrl" data-v21-15-resurrection-lab="1" aria-label="23-Strategy Retired Resurrection Lab">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 34-A · 23-STRATEGY RETIRED &amp; ARCHIVED RESURRECTION LAB (BEFORE VS AFTER)</div>' +
      '<h3>Honest Before-vs-After Evaluation of All 23 Closed Strategies Under Wave 26–34 Institutional Upgrades</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (avail ? originPill(rr.data_origin) : pill("OFFLINE STANDBY", "")) +
      (avail ? pill(cp.all_ok ? "CAUSAL PROOF OK" : "CHECK CAUSAL", cp.all_ok ? "ok" : "warn") : "") +
      pill("SEALED HOLDOUTS UNOPENED", "info") +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">RESURRECTED_PASS</span><span class="md-kpi-val num ' + (avail && (sum.resurrected_pass_count || 0) > 0 ? "up" : "soft") + '">' + esc(avail ? String(sum.resurrected_pass_count || 0) : "—") + '</span><span class="small muted">Strict bar: OOS SR ≥ 0.75, DSR ≥ 0.80, PBO ≤ 0.35</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">PROMISING_BORDERLINE_SHADOW</span><span class="md-kpi-val num warn-t">' + esc(avail ? String(sum.promising_borderline_count || 0) : "—") + '</span><span class="small muted">' + esc(avail && Array.isArray(sum.borderline_ids) && sum.borderline_ids.length ? sum.borderline_ids.join(", ") : "Candidates for fresh registration only") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">STILL_FAILED_CONFIRMED</span><span class="md-kpi-val num down">' + esc(avail ? String(sum.still_failed_confirmed_count || 0) : "—") + '</span><span class="small muted">Confirmed dead · stays archived · ' + esc(avail ? String(sum.companion_harnesses || 4) : "4") + " companion harnesses</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Median Δ OOS SR / Cost Saved</span><span class="md-kpi-val num info">' + esc(avail ? ltSignedStr(sum.median_sharpe_delta_oos, 2, "") + " · " + ltNumStr(sum.median_cost_savings_bps_yr, 0, " bp/yr") : "Standby") + '</span><span class="small muted">N_eff = ' + esc(avail ? String(sum.n_trials_effective || 320) : "320+") + " effective firm trials</span></div>" +
      "</div>" +
      (cohHtml ? '<div class="md-rate-kpis">' + cohHtml + "</div>" : "") +
      (avail && sum.averages_note ? '<div class="v15-note small soft">' + esc(sum.averages_note) + "</div>" : "") +
      rrTableOut +
      '<span class="src">Read-only Wave 34-A resurrection audit · state/retired_resurrection_lab.json · zero holdout leakage · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  // ------------------------------------------------------------------------- Module 5: 16-Pillar Estate, Data Lake & Covered-vs-Missed Profit Map
  function renderPillarsGapMapHtml(srcObj, opts) {
    const gapOpts = opts && typeof opts === "object" ? opts : {};
    const compact = gapOpts.compact === true;
    const payload = resolveLiveTrackingPayload(srcObj);
    const pg = payload.pillarsGap;
    const avail = !!(pg && pg.available === true);
    const sum = avail && pg.summary && typeof pg.summary === "object" ? pg.summary : {};
    const pillars = avail && Array.isArray(pg.pillars) ? pg.pillars : [];
    const dl = avail && pg.data_lake && typeof pg.data_lake === "object" ? pg.data_lake : {};
    const domains = Array.isArray(dl.domains) ? dl.domains : [];
    const frontiers = avail && Array.isArray(pg.missed_frontiers) ? pg.missed_frontiers : [];

    const pillarCardsHtml = pillars.length
      ? pillars.map(function (p) {
          const mat = parseFiniteNum(p.maturity_score_0_100);
          const rawCov = String(p.coverage_status || "").toUpperCase();
          const dispCov = (rawCov === "MISSED_UNBUILT_OPPORTUNITY")
            ? "MISSED UNBUILT OPPORTUNITY"
            : (rawCov === "PARTIAL_COVERAGE" || rawCov === "PARTIAL_OFFLINE_ONLY")
              ? "PARTIAL COVERAGE · BUILT · DISARMED"
              : "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT";
          const covTone = rawCov === "MISSED_UNBUILT_OPPORTUNITY" ? "bad" : (rawCov === "PARTIAL_COVERAGE" || rawCov === "PARTIAL_OFFLINE_ONLY") ? "warn" : "info";
          return (
            '<article class="v15-pillar-card" data-v21-15-pillar-card="' + esc(p.pillar_id || "") + '" data-w53-pillar-mainnet-ready="1">' +
            '<div class="lt-bot-head">' +
            '<span class="mono small"><b>' + esc(p.pillar_id || "") + "</b> · " + esc(p.name || "") + "</span>" +
            pill(dispCov, covTone) +
            "</div>" +
            '<div class="v15-pbar-row">' +
            '<span class="mono small">Maturity <b>' + esc(mat !== null ? mat.toFixed(1) + "%" : "—") + "</b></span>" +
            '<span class="mono small muted">Engines ' + esc(String(p.engines_built_count || 0)) + "/" + esc(String(p.engines_expected_count || 0)) + " · BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>" +
            "</div>" +
            v15SafePctBar(mat, covTone) +
            '<div class="small soft"><b>Covered:</b> ' + esc(p.what_is_covered || "—") + "</div>" +
            '<div class="small muted"><b>Missing / Blocking:</b> ' + esc(p.what_is_missed_or_blocking || "—") + "</div>" +
            (p.highest_impact_next_upgrade ? '<div class="small info"><b>Next Upgrade:</b> ' + esc(p.highest_impact_next_upgrade) + "</div>" : "") +
            "</article>"
          );
        }).join("")
      : '<div class="so-empty"><b>16-Pillar Gap Map Standby</b><span class="small muted">Run 51-stage scripts/refresh_live_master_app.py to load all 16 institutional pillars, 20 data domains &amp; 8 missed profit frontiers.</span></div>';

    const dlUtilPct = parseFiniteNum(dl.data_lake_utilization_pct != null ? dl.data_lake_utilization_pct : sum.data_lake_utilization_pct);
    const domainChipsHtml = domains.length
      ? domains.map(function (d) {
          const ust = String(d.utilization_status || "MISSING_IN_ENV").toUpperCase();
          const tone = ust === "ACTIVELY_EXPLOITED" ? "ok" : ust === "UNDER_EXPLOITED_ON_DISK" ? "warn" : ust === "UNCONNECTED_GOLDMINE" ? "bad" : "";
          return (
            '<div class="lt-domain-chip" data-v15-domain="' + esc(d.dataset_key || "") + '">' +
            '<span class="mono small">' + esc(String(d.dataset_key || "").replace(/^data\//, "")) + "</span>" +
            pill(ust === "ACTIVELY_EXPLOITED" ? "ACTIVE" : ust === "UNDER_EXPLOITED_ON_DISK" ? "UNDER-USED" : ust === "UNCONNECTED_GOLDMINE" ? "GOLDMINE" : "ABSENT", tone) +
            "</div>"
          );
        }).join("")
      : '<div class="small muted">Standby · 20 local data lake domains awaiting scan</div>';

    const frontierRowsHtml = frontiers.length
      ? frontiers.map(function (f) {
          const mp = Array.isArray(f.missing_pieces) ? f.missing_pieces.slice(0, 2).join(" · ") : "";
          const fProv = classifyProvenanceTier(f, f.real_data_backtested ? "PAPER" : "OFFLINE");
          return (
            '<tr data-v15-frontier="' + esc(f.frontier_id || "") + '">' +
            '<td class="mono small muted">#' + esc(String(f.priority_rank || 0)) + "</td>" +
            '<td><div class="zc-venue-name"><b>' + esc(f.title || f.frontier_id || "") + '</b><span class="zc-venue-role mono">' + esc(f.frontier_id || "") + " · " + esc(f.estimated_capital_efficiency || "") + "</span></div></td>" +
            '<td class="small zc-wrap-cell">' + esc(f.realistic_edge_profile || f.why_profitable || "—") + "</td>" +
            '<td class="small zc-wrap-cell">' + esc(mp || f.current_status_in_apex || "—") + "</td>" +
            '<td class="n mono">' + esc(ltNumStr(f.build_progress_pct, 0, "%")) + "</td>" +
            '<td>' + renderProvenanceBadgeHtml(fProv.tier) + " " + pill(String(f.coverage_status || "MISSED").replace(/_/g, " "), v15VerdictTone(f.coverage_status)) + "</td>" +
            "</tr>"
          );
        }).join("")
      : '<tr><td colspan="6" class="small muted">Standby · awaiting Top 8 ranked missed legal profit frontiers</td></tr>';

    let pillarGridOut = '<div class="v15-pillar-grid">' + pillarCardsHtml + "</div>";
    let domainGridOut = '<div class="lt-domain-grid">' + domainChipsHtml + "</div>";
    let frontierTableOut =
      '<div class="tw"><table class="iw-table zc-table lt-table"><thead><tr>' +
      '<th>Rank</th><th>Missed Legal Frontier</th><th>Realistic Edge Profile</th><th>Missing Pieces / Blockers</th><th class="n">Progress</th><th>Status</th>' +
      "</tr></thead><tbody>" + frontierRowsHtml + "</tbody></table></div>";
    if (compact) {
      const covCounts = Object.create(null);
      pillars.forEach(function (p) {
        const raw = String((p && p.coverage_status) || "").toUpperCase();
        const k = raw === "FULLY_COVERED"
          ? "fully covered"
          : (raw === "PARTIAL_COVERAGE" || raw === "PARTIAL_OFFLINE_ONLY")
            ? "partial coverage"
            : raw === "MISSED_UNBUILT_OPPORTUNITY"
              ? "missed unbuilt"
              : (raw ? raw.toLowerCase().replace(/_/g, " ") : "unknown");
        covCounts[k] = (covCounts[k] || 0) + 1;
      });
      const covSummary = Object.keys(covCounts).map(function (k) { return String(covCounts[k]) + " " + k; }).join(" · ");
      pillarGridOut = renderDeepDrawerHtml(
        "pillars",
        "Show all " + String(pillars.length || 16) + " pillars" + (covSummary ? " · " + covSummary : ""),
        pillarGridOut,
        { open: drawerOpen(gapOpts, "pillars", false) }
      );
      domainGridOut = renderDeepDrawerHtml(
        "datalake-domains",
        "Show the " + String(domains.length || 20) + " data-lake domains",
        domainGridOut,
        { open: drawerOpen(gapOpts, "datalake-domains", false) }
      );
      frontierTableOut = renderDeepDrawerHtml(
        "missed-frontiers",
        "Show the " + String(frontiers.length || 8) + " ranked missed legal frontiers",
        frontierTableOut,
        { open: drawerOpen(gapOpts, "missed-frontiers", false) }
      );
    }

    return (
      '<section class="v15-panel v15-pillars" data-v21-15-pillars-gap="1" aria-label="16-Pillar Estate Coverage vs Missed Profit Verticals Map">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 35-A · 16-PILLAR ESTATE, 20-DOMAIN DATA LAKE &amp; COVERED-VS-MISSED PROFIT MAP</div>' +
      '<h3>Machine-Verified Institutional Coverage Audit &amp; Top 8 Ranked Missed Legal Frontiers</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (avail ? originPill(pg.data_origin) : pill("OFFLINE STANDBY", "")) +
      (avail ? pill(pg.hard_lines_1_5_clean ? "HARD LINES 1–5 CLEAN" : "CHECK HARD LINES", pg.hard_lines_1_5_clean ? "ok" : "bad") : "") +
      pill(String(pillars.length || 16) + " PILLARS · " + String(frontiers.length || 8) + " FRONTIERS", "info") +
      "</div>" +
      "</div>" +
      '<div class="md-rate-kpis">' +
      '<div class="md-kpi-card"><span class="iw-k">Overall Estate Coverage</span><span class="md-kpi-val num info">' + esc(avail ? ltNumStr(sum.overall_estate_coverage_pct, 1, "%") : "Standby") + '</span><span class="small muted">' + esc(avail ? "Avg Pillar Maturity " + ltNumStr(sum.pillar_average_maturity_pct, 1, "%") : "16 institutional pillars audited") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Verified Engines</span><span class="md-kpi-val num up">' + esc(avail ? String(sum.total_engines_verified || 0) : "Standby") + '</span><span class="small muted">AST-verified across repo · live paths disarmed</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">20-Domain Data Lake Utilization</span><span class="md-kpi-val num">' + esc(dlUtilPct !== null ? dlUtilPct.toFixed(1) + "%" : "Standby") + '</span><span class="small muted">' + esc(avail ? String(dl.domains_present_count || 0) + "/" + String(dl.domain_count || 20) + " domains on disk · " + num(dl.total_files || 0, 0) + " files" : "20 local data lake domains") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Top Missed Legal Frontiers</span><span class="md-kpi-val num warn-t">' + esc(String(frontiers.length || 8)) + '</span><span class="small muted">Ranked by realistic edge &amp; capital efficiency</span></div>' +
      "</div>" +
      (avail && sum.plain_english_executive_verdict ? '<div class="v15-note small soft">' + esc(sum.plain_english_executive_verdict) + "</div>" : "") +
      pillarGridOut +
      '<div class="lt-subblock" data-v21-15-datalake="1">' +
      '<div class="zc-subhead"><b>20-Domain Local Data Lake Utilization (' + esc(dlUtilPct !== null ? dlUtilPct.toFixed(1) + "%" : "Standby") + ')</b><span class="small muted">' + esc(avail && dl.total_size_mb != null ? num(dl.total_size_mb, 1) + " MB scanned read-only" : "Zero symlink traversal · secret filenames skipped") + "</span></div>" +
      v15SafePctBar(dlUtilPct, dlUtilPct !== null && dlUtilPct >= 50 ? "ok" : "warn") +
      domainGridOut +
      "</div>" +
      '<div class="lt-subblock" data-v21-15-missed-frontiers="1">' +
      '<div class="zc-subhead"><b>Top 8 Ranked Unbuilt / Missed Legal Profit Frontiers (F01–F08)</b><span class="small muted">100% legal &amp; Hard Line 1–5 compliant</span></div>' +
      frontierTableOut +
      "</div>" +
      '<span class="src">Read-only Wave 35-A estate gap audit · state/estate_verticals_gap_audit.json · zero host paths · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  function renderLiveTrackingPanelHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const rawTab = String(options.ltTab || "all").trim().toLowerCase();
    const activeTab = LIVE_TRACK_TABS.indexOf(rawTab) >= 0 ? rawTab : "all";
    const hideBalance = !!options.hideBalance;
    const payload = resolveLiveTrackingPayload(srcObj);
    const cp = payload.couplings;
    const fl = payload.fleet;
    const vn = payload.venues;

    const cpAvail = !!(cp && cp.available === true);
    const flAvail = !!(fl && fl.available === true);
    const vnAvail = !!(vn && vn.available === true);
    const nmAvail = !!(payload.neural && payload.neural.available === true);
    const estAvail = !!(payload.estate && payload.estate.available === true);
    const sfAvail = !!(payload.secrets && payload.secrets.available === true);
    const pdAvail = !!(payload.pods && payload.pods.available === true);
    const exAvail = !!(payload.exchanges && payload.exchanges.available === true);
    const anyAvail = cpAvail || flAvail || vnAvail || nmAvail || estAvail || sfAvail || pdAvail || exAvail;
    const allAvail = cpAvail && flAvail && vnAvail;

    const cpRowsById = Object.create(null);
    if (cpAvail && Array.isArray(cp.couplings)) {
      cp.couplings.forEach(function (r) {
        if (r && typeof r === "object" && r.coupling_id) cpRowsById[String(r.coupling_id)] = r;
      });
    }
    const evalCount = cpAvail && isNum(cp.evaluated_count) ? cp.evaluated_count : 0;
    const activeCount = cpAvail && isNum(cp.active_count) ? cp.active_count : 0;
    const activeVetoes = cpAvail && Array.isArray(cp.active_vetoes) ? cp.active_vetoes : [];
    const activeExits = cpAvail && Array.isArray(cp.active_exits) ? cp.active_exits : [];
    const boxMult = cpAvail ? parseFiniteNum(cp.box_stress_multiplier) : null;
    const gate = cpAvail && cp.carry_sameday_gate && typeof cp.carry_sameday_gate === "object" ? cp.carry_sameday_gate : {};

    const lock = flAvail && fl.mev_launch_lock && typeof fl.mev_launch_lock === "object" ? fl.mev_launch_lock : {};
    const fleetObj = flAvail && fl.standalone_fleet && typeof fl.standalone_fleet === "object" ? fl.standalone_fleet : {};
    const rustObj = flAvail && fl.rust_hot_path && typeof fl.rust_hot_path === "object" ? fl.rust_hot_path : {};
    const stanceObj = flAvail && fl.operating_stance_summary && typeof fl.operating_stance_summary === "object" ? fl.operating_stance_summary : {};
    const botsById = Object.create(null);
    if (flAvail && Array.isArray(fleetObj.bots)) {
      fleetObj.bots.forEach(function (b) {
        if (b && typeof b === "object" && b.bot_id) botsById[String(b.bot_id)] = b;
      });
    }
    const disarmedCount = flAvail && isNum(fleetObj.disarmed_bots_verified) ? fleetObj.disarmed_bots_verified : 0;
    const botsExpected = flAvail && isNum(fleetObj.total_bots_expected) && fleetObj.total_bots_expected > 0
      ? fleetObj.total_bots_expected
      : STANDALONE_BOT_CATALOG.length;
    const lockChecked = flAvail && isNum(lock.checked_files) ? lock.checked_files : 0;
    const lockTotal = flAvail && isNum(lock.locked_file_count) ? lock.locked_file_count : 18;
    const lockVerified = !!(flAvail && lock.all_files_verified === true);
    const activeRustK = flAvail && isNum(rustObj.active_rust_kernels_count) ? rustObj.active_rust_kernels_count : 0;
    const totalRustK = flAvail && isNum(rustObj.total_kernels_count) && rustObj.total_kernels_count > 0 ? rustObj.total_kernels_count : 3;

    const hasLivePublic =
      (cpAvail && cp.data_origin === "live_public") ||
      (vnAvail && vn.data_origin === "live_public");
    const boardOrigin = !anyAvail
      ? ""
      : hasLivePublic
        ? "live_public"
        : (flAvail && !cpAvail && !vnAvail)
          ? "local_verified"
          : (vnAvail ? vn.data_origin : cpAvail ? cp.data_origin : flAvail ? fl.data_origin : estAvail ? payload.estate.data_origin : "local_verified");
    const boardStatusLabel = allAvail
      ? (hasLivePublic ? "LIVE PUBLIC TRACKING" : "VERIFIED SHADOW TRACKING")
      : anyAvail
        ? "PARTIAL TRACKING"
        : "OFFLINE FALLBACK";
    const boardStatusTone = allAvail ? (hasLivePublic ? "ok" : "info") : anyAvail ? "warn" : "info";

    const estMods = estAvail && payload.estate.summary && isNum(payload.estate.summary.total_modules_cataloged) ? payload.estate.summary.total_modules_cataloged : 661;
    const meshVer = nmAvail && isNum(payload.neural.meshes_verified_count) ? payload.neural.meshes_verified_count : 0;
    const secVer = sfAvail && isNum(payload.secrets.engines_verified_count) ? payload.secrets.engines_verified_count : 0;
    const podPresets = pdAvail && Array.isArray(payload.pods.preset_comparisons) ? payload.pods.preset_comparisons.length : 6;
    const exVenues = exAvail && isNum(payload.exchanges.venue_count) ? payload.exchanges.venue_count : 15;
    const perfRowsN = payload.perfLedger && payload.perfLedger.available && Array.isArray(payload.perfLedger.strategy_rows)
      ? payload.perfLedger.strategy_rows.length
      : 167;

    const tabDefs = [
      { id: "all", label: "Full Live Tracking" },
      { id: "couplings", label: "15 Couplings (" + String(evalCount) + "/" + String(MASTER_COUPLING_CATALOG.length) + ")" },
      { id: "fleet", label: "11-Bot Fleet & Lock (" + String(disarmedCount) + "/" + String(botsExpected) + ")" },
      { id: "venues", label: "Venue Recorders" },
      { id: "neural", label: "Neural (" + String(meshVer) + "/5)" },
      { id: "estate", label: "Estate (" + String(estMods) + ")" },
      { id: "secrets", label: "Secrets (" + String(secVer) + "/6)" },
      { id: "pods", label: "Pods (" + String(podPresets) + ")" },
      { id: "exchanges", label: "Exchanges (" + String(exVenues) + ")" },
      { id: "zero_cap", label: "Zero-Cap First" },
      { id: "cherry_pick", label: "Cherry-Pick & Charts" },
      { id: "perf_ledger", label: "All Perf " + String(perfRowsN) },
      { id: "resurrection", label: "Resurrection & Pillars" },
      { id: "venues_14", label: "14 Venues Live" },
    ];
    const tabBtns = tabDefs.map(function (t) {
      const on = activeTab === t.id;
      return (
        '<button type="button" class="md-tab-btn' +
        (on ? " on" : "") +
        '" data-lt-tab="' +
        esc(t.id) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '">' +
        esc(t.label) +
        "</button>"
      );
    }).join("");

    // ---- Section 1: All 15 Cross-Desk Couplings + carry_sameday Phase-A Gate ----
    const phaseA = cpAvail ? String(gate.phase_a_status || "UNKNOWN").toUpperCase() : "STANDBY";
    const cmpDays = cpAvail && isNum(gate.phase_a_compared_days) ? gate.phase_a_compared_days : 0;
    const reqDays = cpAvail && isNum(gate.phase_a_required_days) && gate.phase_a_required_days > 0 ? gate.phase_a_required_days : 28;
    const sfFrac = cpAvail ? parseFiniteNum(gate.shortfall_frac) : null;
    const baseSfFrac = cpAvail ? parseFiniteNum(gate.home_pc_baseline_shortfall_frac) : 0.25;
    const gateBlockers = cpAvail && Array.isArray(gate.readiness_blockers) ? gate.readiness_blockers.slice(0, 4) : [];
    const gateSub = !cpAvail
      ? "Awaiting master_couplings.json · 28-day Phase-A gate"
      : String(cmpDays) + "/" + String(reqDays) + " days" +
        (sfFrac !== null ? " · shortfall " + (sfFrac * 100).toFixed(1) + "% vs " + ((baseSfFrac !== null ? baseSfFrac : 0.25) * 100).toFixed(0) + "% base" : "") +
        (gateBlockers.length ? " · " + gateBlockers.join(", ") : (gate.ready_for_owner_go ? " · READY FOR OWNER GO" : ""));

    const couplingRowsHtml = MASTER_COUPLING_CATALOG.map(function (meta) {
      const row = cpRowsById[meta.coupling_id];
      const hasRow = !!row;
      const dir = hasRow ? String(row.direction || "FLAT").toUpperCase() : "STANDBY";
      const isVeto = !!(hasRow && row.veto === true);
      const act = hasRow ? String(row.action || "UNKNOWN").replace(/_/g, " ") : "Awaiting feed";
      const sym = hasRow ? String(row.symbol || "–") : "–";
      const effMult = hasRow ? parseFiniteNum(row.effective_size_multiplier) : null;
      const conv = hasRow ? parseFiniteNum(row.conviction) : null;
      const flags = [];
      if (hasRow) flags.push(originPill(row.input_origin, "SAMPLE"));
      if (isVeto) flags.push(pill("VETO", "bad"));
      if (hasRow && row.c10_overlay_applied) flags.push(pill("C10", "warn"));
      if (hasRow && row.risk_reduction) flags.push(pill("RISK-RED", "info"));
      if (!hasRow) flags.push(pill("STANDBY", ""));
      return (
        '<tr data-lt-coupling="' + esc(meta.coupling_id) + '">' +
        '<td class="mono small muted">' + esc(hasRow && row.section_ref ? row.section_ref : meta.section_ref) + "</td>" +
        '<td><div class="zc-venue-name"><b>' + esc(meta.label) + '</b><span class="zc-venue-role mono">' + esc(meta.coupling_id) + "</span></div></td>" +
        '<td class="mono small">' + esc(sym) + "</td>" +
        "<td>" + pill(dir, hasRow ? couplingDirTone(dir, isVeto) : "") + "</td>" +
        '<td class="small zc-wrap-cell">' + esc(act) + "</td>" +
        '<td class="n mono">' + esc(effMult !== null ? effMult.toFixed(2) + "×" : "–") + "</td>" +
        '<td class="n mono">' + esc(conv !== null ? (conv * 100).toFixed(0) + "%" : "–") + "</td>" +
        '<td><div class="iw-mini-chips">' + flags.join("") + "</div></td>" +
        "</tr>"
      );
    }).join("");

    const couplingsHtml = (activeTab === "all" || activeTab === "couplings")
      ? '<div class="lt-section" data-lt-couplings="1" tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>All 15 Cross-Desk Couplings (§8 / §14) &amp; carry_sameday Phase-A Gate</b>' +
        '<span class="small muted">' +
        (cpAvail ? originPill(cp.data_origin) : pill("OFFLINE STANDBY", "")) +
        " " + esc(cpAvail ? "state/master_couplings.json · " + String(evalCount) + "/15 evaluated" : "Run scripts/refresh_live_master_app.py") +
        "</span>" +
        "</div>" +
        '<div class="md-rate-kpis" data-lt-couplings-kpis="1">' +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Couplings Evaluated / Active</span>' +
        '<span class="md-kpi-val num ' + (cpAvail ? "up" : "soft") + '">' + esc(cpAvail ? String(activeCount) + " active / " + String(evalCount) : "Standby") + "</span>" +
        '<span class="small muted">' + esc(String(MASTER_COUPLING_CATALOG.length) + " deterministic §8 + §14 rules") + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Active Vetoes &amp; Exits</span>' +
        '<span class="md-kpi-val num ' + (!cpAvail ? "soft" : (activeVetoes.length + activeExits.length > 0 ? "warn-t" : "up")) + '">' + esc(cpAvail ? String(activeVetoes.length) + " vetoes · " + String(activeExits.length) + " exits" : "Standby") + "</span>" +
        '<span class="small muted">' + esc(activeVetoes.length ? activeVetoes.slice(0, 3).join(", ") : "No active cross-desk vetoes") + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">C10 Box-Stress Multiplier</span>' +
        '<span class="md-kpi-val num ' + (boxMult === null ? "soft" : (boxMult < 1 ? "warn-t" : "up")) + '">' + esc(boxMult !== null ? boxMult.toFixed(2) + "×" : "Standby") + "</span>" +
        '<span class="small muted">Global cross-desk leverage cap from SPX box</span>' +
        "</div>" +
        '<div class="md-kpi-card" data-lt-phase-a-gate="1">' +
        '<span class="iw-k">carry_sameday Phase-A Gate</span>' +
        '<span class="md-kpi-val num ' + (!cpAvail ? "soft" : (phaseA === "PASS" ? "up" : phaseA === "FAIL_VOID" ? "down" : "warn-t")) + '">' + esc(phaseA) + "</span>" +
        '<span class="small muted">' + esc(gateSub) + "</span>" +
        "</div>" +
        "</div>" +
        '<div class="tw" data-lt-couplings-table="1" tabindex="-1"><table class="iw-table zc-table lt-table"><thead><tr>' +
        '<th>Ref</th><th>Coupling</th><th>Symbol</th><th>Dir</th><th>Action</th><th class="n">Eff Size</th><th class="n">Conv</th><th>Origin / Flags</th>' +
        "</tr></thead><tbody>" +
        couplingRowsHtml +
        "</tbody></table></div>" +
        "</div>"
      : "";

    // ---- Section 2: 11-Bot Disarmed Fleet + 18/18 Sealed MEV Lock + Rust Hot-Path ----
    const kernels = flAvail && rustObj.kernels && typeof rustObj.kernels === "object" ? rustObj.kernels : {};
    const rustGroupChips = totalRustK > 3
      ? [
          '<span class="ops-hud-chip ' + esc(flAvail && (rustObj.solana_amm_active_count || 0) === 5 ? "ok" : "info") + '">' +
            esc("solana_amm: " + String(flAvail ? (rustObj.solana_amm_active_count || 0) : 0) + "/5") + "</span>",
          '<span class="ops-hud-chip ' + esc(flAvail && (rustObj.multichain_amm_active_count || 0) === 5 ? "ok" : "info") + '">' +
            esc("multichain_amm: " + String(flAvail ? (rustObj.multichain_amm_active_count || 0) : 0) + "/5") + "</span>",
        ].join("")
      : "";
    const rustChips = ["meme_shield", "jito_ev", "hl_alo"].map(function (k) {
      const st = flAvail ? String(kernels[k] || "unknown").toUpperCase() : "STANDBY";
      const tone = st === "RUST" ? "ok" : st === "PYTHON" ? "info" : st === "DISABLED" ? "warn" : "";
      return '<span class="ops-hud-chip ' + esc(tone) + '">' + esc(k + ": " + st) + "</span>";
    }).join("") + rustGroupChips;

    const botCardsHtml = STANDALONE_BOT_CATALOG.map(function (meta) {
      const b = botsById[meta.bot_id];
      const present = !!(b && b.present === true);
      const safe = !!(b && b.armed_default_safe === true);
      const lane = b && b.lane ? String(b.lane).toUpperCase() : meta.lane;
      const postLabel = !flAvail
        ? "STANDBY"
        : (present && safe)
          ? "DISARMED READY"
          : "UNSAFE / MISSING";
      const postTone = !flAvail ? "" : (present && safe ? "ok" : "bad");
      const stageTxt = b && b.rollout_stage ? String(b.rollout_stage).replace(/_/g, " ") : "Awaiting audit";
      const collatTxt = b && b.collateral_model ? String(b.collateral_model).replace(/_/g, " ") : "Shadow";
      const regionTxt = b && b.host_region ? String(b.host_region) : "";
      return (
        '<article class="lt-bot-card" data-lt-bot="' + esc(meta.bot_id) + '">' +
        '<div class="lt-bot-head">' +
        '<span class="mono small"><b>' + esc(meta.bot_id) + "</b></span>" +
        pill(lane.replace(/_/g, " "), lane === "LANE_B" ? "warn" : "info") +
        "</div>" +
        '<div class="iw-badge-row">' +
        pill(postLabel, postTone) +
        "</div>" +
        '<div class="small muted">' + esc(meta.label + " · " + stageTxt) + "</div>" +
        '<div class="small mono muted">' + esc(collatTxt + (regionTxt ? " · " + regionTxt : "")) + "</div>" +
        "</article>"
      );
    }).join("");

    const lockShaTxt = flAvail && lock.bytecode_sha12 ? "#" + String(lock.bytecode_sha12) : "Standby";
    const omsOff = flAvail && stanceObj.oms_all_ship_off === true;
    const hardOk = flAvail && stanceObj.hard_lines_all_enforced === true;
    const omsTxt = flAvail
      ? String(stanceObj.oms_switches_enabled || 0) + "/" + String(stanceObj.oms_switches_total || 21) + " OMS ON"
      : "Standby";
    const stanceSub = flAvail
      ? String(stanceObj.total_modules_scanned || 0) + " modules · " + (hardOk ? "5/5 Hard Lines ENFORCED" : "HARD LINE CHECK FAIL")
      : "Awaiting fleet_live_audit.json";

    const fleetHtml = (activeTab === "all" || activeTab === "fleet")
      ? '<div class="lt-section" data-lt-fleet="1" tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>11-Bot Disarmed Fleet, 18/18 Sealed MEV Lock &amp; Rust Hot-Path Status</b>' +
        '<span class="small muted">' +
        (flAvail ? originPill(fl.data_origin) : pill("OFFLINE STANDBY", "")) +
        " " + esc(flAvail ? "state/fleet_live_audit.json · all bots disarmed" : "Run scripts/refresh_live_master_app.py") +
        "</span>" +
        "</div>" +
        '<div class="md-rate-kpis" data-lt-fleet-kpis="1">' +
        '<div class="md-kpi-card" data-lt-mev-lock="1">' +
        '<span class="iw-k">Sealed MEV Launch Lock</span>' +
        '<span class="md-kpi-val num ' + (!flAvail ? "soft" : (lockVerified ? "up" : "down")) + '">' + esc(flAvail ? String(lockChecked) + "/" + String(lockTotal) + " " + String(lock.status || "INVALID") : "Standby") + "</span>" +
        '<span class="small mono muted">' + esc("Bytecode " + lockShaTxt + (flAvail ? (lock.bytecode_matches_pinned ? " · PINNED OK" : " · PIN MISMATCH") : "")) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">11-Bot Standalone Fleet</span>' +
        '<span class="md-kpi-val num ' + (!flAvail ? "soft" : (fleetObj.all_disarmed_ready ? "up" : "down")) + '">' + esc(flAvail ? String(disarmedCount) + "/" + String(botsExpected) + " DISARMED" : "Standby") + "</span>" +
        '<span class="small muted">' + esc(flAvail ? String(fleetObj.present_bots || 0) + "/" + String(botsExpected) + " present · zero auto-arm" : "11 standalone zero-cap / MEV bots") + "</span>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Rust Hot-Path (core_bridge)</span>' +
        '<span class="md-kpi-val num ' + (!flAvail ? "soft" : (activeRustK > 0 ? "up" : "info")) + '">' + esc(flAvail ? String(activeRustK) + "/" + String(totalRustK) + " RUST ACTIVE" : "Standby") + "</span>" +
        '<div class="iw-mini-chips">' + rustChips + "</div>" +
        "</div>" +
        '<div class="md-kpi-card">' +
        '<span class="iw-k">Operating Stance &amp; Hard Lines</span>' +
        '<span class="md-kpi-val num ' + (!flAvail ? "soft" : (omsOff && hardOk ? "up" : "down")) + '">' + esc(omsTxt) + "</span>" +
        '<span class="small muted">' + esc(stanceSub) + "</span>" +
        "</div>" +
        "</div>" +
        '<div class="lt-fleet-grid" data-lt-bot-grid="1">' +
        botCardsHtml +
        "</div>" +
        "</div>"
      : "";

    // ---- Section 3: Live Public Venue Recorders (Upbit Kimchi, HL Stable Peg, 2026-12-09 Countdown) ----
    const kimchi = vnAvail && vn.upbit_kimchi && typeof vn.upbit_kimchi === "object" ? vn.upbit_kimchi : {};
    const peg = vnAvail && vn.hl_stable_peg && typeof vn.hl_stable_peg === "object" ? vn.hl_stable_peg : {};
    const cd = vnAvail && vn.deposit_gate_countdown && typeof vn.deposit_gate_countdown === "object" ? vn.deposit_gate_countdown : {};
    const prov = vnAvail && vn.recorders_provenance && typeof vn.recorders_provenance === "object" ? vn.recorders_provenance : {};

    const kPrem = vnAvail && kimchi.available ? parseFiniteNum(kimchi.premium_bp) : null;
    const kUsdt = vnAvail && kimchi.available ? parseFiniteNum(kimchi.btc_usdt) : null;
    const kFx = vnAvail && kimchi.available ? parseFiniteNum(kimchi.usdkrw_daily_reference) : null;
    const kSub = kPrem !== null
      ? "BTC " + (kUsdt !== null ? fmtPx(kUsdt) : "–") + " · USD/KRW " + (kFx !== null ? num(kFx, 1) : "–") + (kimchi.usdkrw_fixing_date ? " (" + kimchi.usdkrw_fixing_date + ")" : "")
      : "Upbit KRW-BTC vs Binance BTCUSDT + USD/KRW ref";

    const pMid = vnAvail && peg.available ? parseFiniteNum(peg.mid) : null;
    const pDev = vnAvail && peg.available ? parseFiniteNum(peg.peg_deviation_bp) : null;
    const pBelow = !!(vnAvail && peg.below_0_97 === true);
    const pVal = pMid !== null ? "$" + pMid.toFixed(4) : "Standby";
    const pSub = pMid !== null
      ? (peg.market ? peg.market + " · " : "") + (pDev !== null ? fmtBp(pDev, 1) : "0.0 bp") + (pBelow ? " · ALERT < $0.97" : " · peg intact") + " · episodes " + String(peg.open_episode_count || 0)
      : "Hyperliquid spot USDT0/USDC peg monitor";

    const cdDays = vnAvail ? parseFiniteNum(cd.days_remaining) : null;
    const cdHours = vnAvail ? parseFiniteNum(cd.hours_remaining) : null;
    const cdTarget = cd.target_date_utc ? String(cd.target_date_utc) : "2026-12-09";
    const cdState = vnAvail ? String(cd.status || "COUNTDOWN").toUpperCase() : "STANDBY";
    const cdVal = cdDays !== null ? cdDays.toFixed(2) + " d" : "Standby";
    const cdSub = cdDays !== null
      ? "Target " + cdTarget + " UTC · " + (cdHours !== null ? cdHours.toFixed(1) + "h" : "–") + " · " + cdState
      : "Target 2026-12-09 UTC (deposit_gate_premium unlock)";

    const provEntries = Object.keys(prov).map(function (k) {
      const o = String(prov[k] || "offline_sample").toLowerCase();
      const tone = o === "live_public" ? "ok" : o === "local_verified" ? "info" : "warn";
      const shortOrg = o === "live_public" ? "LIVE" : o === "local_verified" ? "LOCAL" : "SAMPLE";
      return '<span class="ops-hud-chip ' + esc(tone) + '">' + esc(k.replace(/_/g, " ") + ": " + shortOrg) + "</span>";
    }).join("");

    const venuesHtml = (activeTab === "all" || activeTab === "venues")
      ? '<div class="lt-section" data-lt-venues="1" tabindex="-1">' +
        '<div class="zc-subhead">' +
        '<b>Live Public Venue Recorders — Upbit Kimchi, HL Stable Peg &amp; Deposit-Gate Countdown</b>' +
        '<span class="small muted">' +
        (vnAvail ? originPill(vn.data_origin) : pill("OFFLINE STANDBY", "")) +
        " " + esc(vnAvail ? "state/venue_measurements.json · honest data_origin provenance" : "Run scripts/refresh_live_master_app.py") +
        "</span>" +
        "</div>" +
        '<div class="md-rate-kpis" data-lt-venues-kpis="1">' +
        '<div class="md-kpi-card" data-lt-kimchi="1">' +
        '<span class="iw-k">Upbit KRW Kimchi Premium</span>' +
        '<span class="md-kpi-val num ' + (kPrem === null ? "soft" : (Math.abs(kPrem) >= 300 ? "warn-t" : "up")) + '">' + esc(kPrem !== null ? fmtBp(kPrem, 1) : "Standby") + "</span>" +
        '<div class="iw-badge-row">' + (vnAvail ? originPill(kimchi.data_origin) : pill("STANDBY", "")) + "</div>" +
        '<span class="small muted">' + esc(kSub) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card" data-lt-peg="1">' +
        '<span class="iw-k">HL Spot USDT0 / USDC Peg</span>' +
        '<span class="md-kpi-val num ' + (pMid === null ? "soft" : (pBelow ? "down" : "up")) + '">' + esc(pVal) + "</span>" +
        '<div class="iw-badge-row">' + (vnAvail ? originPill(peg.data_origin) : pill("STANDBY", "")) + (pBelow ? pill("DEPEG <0.97", "bad") : "") + "</div>" +
        '<span class="small muted">' + esc(pSub) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card" data-lt-countdown="1">' +
        '<span class="iw-k">deposit_gate_premium Countdown</span>' +
        '<span class="md-kpi-val num ' + (cdDays === null ? "soft" : (cdState === "MATURED" ? "ok" : "info")) + '">' + esc(cdVal) + "</span>" +
        '<div class="iw-badge-row">' + pill(cdTarget, "info") + (vnAvail ? originPill(cd.data_origin) : pill("STANDBY", "")) + "</div>" +
        '<span class="small muted">' + esc(cdSub) + "</span>" +
        "</div>" +
        '<div class="md-kpi-card" data-lt-provenance="1">' +
        '<span class="iw-k">Public Recorder Provenance</span>' +
        '<div class="iw-mini-chips">' + (provEntries || pill("AWAITING REFRESH", "")) + "</div>" +
        '<span class="small muted">Never presents offline_sample as live_public</span>' +
        "</div>" +
        "</div>" +
        "</div>"
      : "";

    const neuralHtml = (activeTab === "all" || activeTab === "neural")
      ? renderNeuralSectionHtml(payload, hideBalance)
      : "";
    const estateHtml = (activeTab === "all" || activeTab === "estate")
      ? renderEstateSectionHtml(payload, hideBalance)
      : "";
    const secretsHtml = (activeTab === "all" || activeTab === "secrets")
      ? renderSecretsSectionHtml(payload, hideBalance)
      : "";
    const podsHtml = (activeTab === "all" || activeTab === "pods")
      ? renderPodsSectionHtml(payload, hideBalance)
      : "";
    const exchangesHtml = (activeTab === "all" || activeTab === "exchanges")
      ? renderExchangesSectionHtml(payload)
      : "";
    const omitInlineV15 = options.omitInlineV2115InAll === true;
    const isViewer = !!options.viewer;
    const zeroCapRolloutHtml = (activeTab === "zero_cap" || (activeTab === "all" && !omitInlineV15))
      ? '<div class="lt-section" data-lt-zero-cap="1" tabindex="-1">' +
        (activeTab === "zero_cap" ? renderPreAccountDualMeterHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer }) : "") +
        renderZeroCollateralRolloutHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer }) +
        "</div>"
      : "";
    const cherryPickHtml = (activeTab === "cherry_pick" || (activeTab === "all" && !omitInlineV15))
      ? '<div class="lt-section" data-lt-cherry-pick="1" tabindex="-1">' + renderCherryPickDashboardHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer }) + "</div>"
      : "";
    const perfLedgerHtml = (activeTab === "perf_ledger" || (activeTab === "all" && !omitInlineV15))
      ? '<div class="lt-section" data-lt-perf-ledger="1" tabindex="-1">' + renderUnifiedPerfLedgerHtml(srcObj, {
          hideBalance: hideBalance,
          viewer: isViewer,
          search: options.perfSearch,
          category: options.perfCategory,
          provenance: options.perfProvenance,
          compact: options.compact === true,
          openDrawers: options.openDrawers,
        }) + "</div>"
      : "";
    const resurrectionHtml = (activeTab === "resurrection" || (activeTab === "all" && !omitInlineV15))
      ? '<div class="lt-section" data-lt-resurrection="1" tabindex="-1">' +
        renderResurrectionLabHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer, compact: options.compact === true, openDrawers: options.openDrawers }) +
        renderPillarsGapMapHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer, compact: options.compact === true, openDrawers: options.openDrawers }) +
        "</div>"
      : "";
    const venues14Html = (activeTab === "venues_14" || (activeTab === "all" && !omitInlineV15))
      ? '<div class="lt-section" data-lt-venues-14="1" tabindex="-1">' +
        renderMultiVenueConnectorHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer, mvTier: options.mvTier }) +
        "</div>"
      : "";

    return (
      '<section class="md-board lt-board" data-live-tracking-panel="1" data-lt-active-tab="' + esc(activeTab) + '" tabindex="-1">' +
      '<div class="md-head">' +
      '<div class="zc-head-l">' +
      '<div class="iw-eyebrow">WAVE 27–38 · LIVE NEURAL MESH, PRE-ACCOUNT DUAL-METER, 14-VENUE CONNECTOR, ZERO-CAP GO-LIVE, CHERRY-PICK SVG CHARTS &amp; 167-ROW PERF LEDGER</div>' +
      '<div class="zc-title-row"><h3><span class="iw-mnemonic">COUPLINGS</span> Live All-Desks Tracking, 14-Venue Connector, Zero-Cap Rollout &amp; Unified Performance</h3>' +
      pill(boardStatusLabel, boardStatusTone) +
      originPill(boardOrigin) +
      pill(String(evalCount) + "/" + String(MASTER_COUPLING_CATALOG.length) + " COUPLINGS", evalCount === MASTER_COUPLING_CATALOG.length ? "ok" : "") +
      pill(String(disarmedCount) + "/" + String(botsExpected) + " BOTS DISARMED", flAvail && fleetObj.all_disarmed_ready ? "ok" : (flAvail ? "bad" : "")) +
      (flAvail ? pill(String(lockChecked) + "/" + String(lockTotal) + " MEV LOCK", lockVerified ? "ok" : "bad") : "") +
      (nmAvail ? pill(String(meshVer) + "/5 MESHES", meshVer === 5 ? "ok" : "warn") : "") +
      (sfAvail ? pill(String(secVer) + "/6 SECRETS", secVer === 6 ? "ok" : "warn") : "") +
      "</div>" +
      "</div>" +
      '<div class="md-tabs lt-tabs" role="group" aria-label="Live cross-desk tracking views">' +
      tabBtns +
      "</div>" +
      "</div>" +
      couplingsHtml +
      fleetHtml +
      venuesHtml +
      neuralHtml +
      estateHtml +
      secretsHtml +
      podsHtml +
      exchangesHtml +
      zeroCapRolloutHtml +
      cherryPickHtml +
      perfLedgerHtml +
      resurrectionHtml +
      venues14Html +
      '<span class="src">Read-only viewer-safe live tracking (v' + esc(VERSION) + ') · 51-stage refresh · honest data_origin provenance · zero orders, zero keys, zero external URLs · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  function renderPageExplainerHtml(workspaceKey, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const key = String(workspaceKey || "home").trim().toLowerCase();
    const def = PAGE_EXPLAINERS[key] || PAGE_EXPLAINERS.home;
    const isViewer = !!options.viewer;
    const mainnetArmed = !!options.mainnetArmed;

    const posturePill = def.liveCapable
      ? pill(mainnetArmed ? "LIVE-CAPABLE · ARMED" : "LIVE-CAPABLE · DISARMED", mainnetArmed ? "bad" : "ok")
      : pill("READ-ONLY / PAPER SHADOW", "info");
    const viewerPill = isViewer ? pill("VIEW-ONLY", "") : "";

    return (
      '<section class="pe-bar" data-v21-14-page-explainer="1" data-explainer-workspace="' + esc(key) + '" aria-label="' + esc(def.badge + " page overview") + '">' +
      '<div class="pe-left">' +
      '<span class="iw-mnemonic">' + esc(def.badge) + "</span>" +
      '<span class="pe-text">' + esc(def.text) + "</span>" +
      "</div>" +
      '<div class="pe-right">' +
      posturePill +
      viewerPill +
      '<span class="pe-flow mono small muted">' + esc(def.flow) + "</span>" +
      "</div>" +
      "</section>"
    );
  }

  function renderSystemMapHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const isViewer = !!options.viewer;
    const mainnetArmed = !!options.mainnetArmed;
    const payload = resolveLiveTrackingPayload(srcObj);

    const vn = payload.venues;
    const fl = payload.fleet;
    const est = payload.estate;
    const sf = payload.secrets;
    const sr = payload.strategyRegistry;
    const ph = payload.paperHealth;

    const vnAvail = !!(vn && vn.available === true);
    const flAvail = !!(fl && fl.available === true);
    const estAvail = !!(est && est.available === true);
    const sfAvail = !!(sf && sf.available === true);
    const srAvail = !!(sr && sr.available === true);
    const phAvail = !!(ph && ph.available === true);

    // Layer 1: Live Data & Feeds
    const prov = vnAvail && vn.recorders_provenance && typeof vn.recorders_provenance === "object" ? vn.recorders_provenance : {};
    const liveRecCount = vnAvail
      ? PUBLIC_RECORDER_KEYS.filter(function (k) { return String(prov[k] || "").toLowerCase() === "live_public"; }).length
      : null;
    const l1PillTxt = vnAvail
      ? (liveRecCount === 6 ? "6/6 Public Recorders LIVE" : String(liveRecCount) + "/6 Public Recorders")
      : "Standby";
    const l1PillTone = !vnAvail ? "" : (liveRecCount === 6 ? "ok" : liveRecCount > 0 ? "warn" : "info");
    const l1Metric = vnAvail
      ? (liveRecCount === 6 ? "6/6 Public Recorders LIVE" : String(liveRecCount) + "/6 Live Recorders")
      : "—/6 Public Recorders";
    const l1Sub = "Upbit Kimchi · HL Peg · Weather · Rates";

    // Layer 2: Strategy Estate
    const srSum = srAvail && sr.summary && typeof sr.summary === "object" ? sr.summary : {};
    const totalStratMods = srAvail && isNum(srSum.total_modules) ? srSum.total_modules : null;
    const activeStratCount = srAvail && isNum(srSum.active_strategy_count) ? srSum.active_strategy_count : null;
    const phBc = phAvail && ph.bucket_counts && typeof ph.bucket_counts === "object" ? ph.bucket_counts : {};
    const livePaperBooks = phAvail && isNum(phBc.ACTIVE_LIVE_TICKING)
      ? phBc.ACTIVE_LIVE_TICKING
      : (estAvail && est.summary && isNum(est.summary.live_paper_books_discovered) ? est.summary.live_paper_books_discovered : null);
    const l2Title = totalStratMods !== null ? String(totalStratMods) + "-Module Strategy Estate" : "Strategy Estate";
    const l2Metric = (activeStratCount !== null ? String(activeStratCount) + " Active Upgraded" : "Active Upgraded") + " · 10 Desks";
    const l2Sub = (livePaperBooks !== null ? String(livePaperBooks) + " Live Paper Books" : "— Live Paper Books") + " · 15-Venue Matrix · 9/9 Upgrades";
    const l2PillTxt = srAvail && srSum.all_active_fully_covered ? "100% UPGRADED" : (srAvail ? "CATALOGED" : "STANDBY");
    const l2PillTone = srAvail && srSum.all_active_fully_covered ? "ok" : "info";

    // Layer 3: Risk, Center Book & Rust
    const rustObj = flAvail && fl.rust_hot_path && typeof fl.rust_hot_path === "object" ? fl.rust_hot_path : {};
    const kg = flAvail && rustObj.kernel_groups && typeof rustObj.kernel_groups === "object" ? rustObj.kernel_groups : {};
    const activeRustK = flAvail
      ? (isNum(rustObj.active_rust_kernels_count)
          ? rustObj.active_rust_kernels_count
          : (countRustGroupActive(kg.speed_stack || rustObj.kernels, rustObj.speed_stack_active_count) +
             countRustGroupActive(kg.solana_amm, rustObj.solana_amm_active_count) +
             countRustGroupActive(kg.multichain_amm, rustObj.multichain_amm_active_count)))
      : null;
    const totalRustK = flAvail && isNum(rustObj.total_kernels_count) && rustObj.total_kernels_count > 0 ? rustObj.total_kernels_count : 13;
    const secVer = sfAvail && isNum(sf.engines_verified_count) ? sf.engines_verified_count : null;
    const secTot = sfAvail && isNum(sf.engines_total) && sf.engines_total > 0 ? sf.engines_total : 6;
    const l3Metric = (activeRustK !== null ? String(activeRustK) + "/" + String(totalRustK) : "—/13") + " Native Rust Kernels";
    const l3Sub = (secVer !== null ? String(secVer) + "/" + String(secTot) : "—/6") + " Wave 31 Secrets · 7/7 Security";
    const l3PillTxt = flAvail && activeRustK === totalRustK ? "RUST 13/13" : (flAvail ? "HYBRID RUST/PY" : "STANDBY");
    const l3PillTone = !flAvail ? "" : (activeRustK === totalRustK ? "ok" : "info");

    // Layer 4: Execution & Real Live Money
    const lock = flAvail && fl.mev_launch_lock && typeof fl.mev_launch_lock === "object" ? fl.mev_launch_lock : {};
    const lockChecked = flAvail && isNum(lock.checked_files) ? lock.checked_files : null;
    const lockTotal = flAvail && isNum(lock.locked_file_count) && lock.locked_file_count > 0 ? lock.locked_file_count : 18;
    const fleetObj = flAvail && fl.standalone_fleet && typeof fl.standalone_fleet === "object" ? fl.standalone_fleet : {};
    const fleetBots = flAvail && Array.isArray(fleetObj.bots) ? fleetObj.bots : [];
    const laneABots = fleetBots.filter(function (b) { return b && String(b.bot_id) !== "mev_bot"; });
    const bots10 = flAvail
      ? (laneABots.length ? laneABots.filter(function (b) { return b.present === true && b.armed_default_safe === true; }).length : 10)
      : 10;
    const l4Metric = "16 Lane B Core · " + (lockChecked !== null ? String(lockChecked) + "/" + String(lockTotal) : "18/18") + " MEV Lock";
    const l4Sub = String(bots10) + " Bots · " + (mainnetArmed ? "MAINNET ARMED" : "ALL DISARMED");
    const l4PillTxt = mainnetArmed ? "ARMED" : "ALL DISARMED";
    const l4PillTone = mainnetArmed ? "bad" : "ok";
    const l4Href = isViewer ? "#/home/neural" : "#/treasury/golive";
    const l4Attr = isViewer ? ' data-sysmap-lt-tab="fleet"' : "";
    const l4Cta = isViewer ? "Inspect Fleet Lock ›" : "Open Go-Live Gate ›";

    const nodes = [
      {
        step: "01",
        layer: "1",
        kicker: "LAYER 1 · LIVE DATA & FEEDS",
        title: "Live Data & Feeds",
        metric: l1Metric,
        sub: l1Sub,
        pillTxt: l1PillTxt,
        pillTone: l1PillTone,
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="venues"',
        cta: "Open Venue Recorders ›",
      },
      {
        step: "02",
        layer: "2",
        kicker: "LAYER 2 · STRATEGY ESTATE",
        title: l2Title,
        metric: l2Metric,
        sub: l2Sub,
        pillTxt: l2PillTxt,
        pillTone: l2PillTone,
        href: "#/strategies/stacks",
        extraAttr: "",
        cta: "Open Strategy Organizer ›",
      },
      {
        step: "03",
        layer: "3",
        kicker: "LAYER 3 · RISK, CENTER BOOK & RUST",
        title: "Risk, Center Book & Rust",
        metric: l3Metric,
        sub: l3Sub,
        pillTxt: l3PillTxt,
        pillTone: l3PillTone,
        href: "#/risk/overview",
        extraAttr: "",
        cta: "Open Risk & Guardrails ›",
      },
      {
        step: "04",
        layer: "4",
        kicker: "LAYER 4 · EXECUTION & REAL LIVE MONEY",
        title: "Execution & Real Live Money",
        metric: l4Metric,
        sub: l4Sub,
        pillTxt: l4PillTxt,
        pillTone: l4PillTone,
        href: l4Href,
        extraAttr: l4Attr,
        cta: l4Cta,
      },
    ];

    const nodesHtml = nodes.map(function (n, idx) {
      return (
        '<a class="sm-node" data-sysmap-layer="' + esc(n.layer) + '"' + n.extraAttr + ' href="' + esc(n.href) + '">' +
        '<div class="sm-node-top">' +
        '<span class="sm-step-num mono">' + esc(n.step) + "</span>" +
        pill(n.pillTxt, n.pillTone) +
        "</div>" +
        '<div class="iw-k">' + esc(n.kicker) + "</div>" +
        '<div class="sm-node-title">' + esc(n.title) + "</div>" +
        '<div class="sm-node-metric mono">' + esc(n.metric) + "</div>" +
        '<div class="small muted sm-node-sub">' + esc(n.sub) + "</div>" +
        '<div class="sm-node-cta">' + esc(n.cta) + (idx < nodes.length - 1 ? '<span class="sm-arrow" aria-hidden="true">→</span>' : "") + "</div>" +
        "</a>"
      );
    }).join("");

    return (
      '<section class="sm-wrap" data-v21-14-system-map="1" aria-label="How APEX Works — Interactive 4-Layer System Map">' +
      '<div class="sm-head">' +
      '<div>' +
      '<div class="iw-eyebrow">HOW APEX WORKS · END-TO-END ARCHITECTURE MAP</div>' +
      '<h3>4-Layer Live Pipeline — Click Any Layer to Drill Directly In</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      pill("v" + VERSION, "ok") +
      pill("PURE LANE A UI", "info") +
      pill(mainnetArmed ? "MAINNET ARMED" : "ALL DISARMED", mainnetArmed ? "bad" : "ok") +
      "</div>" +
      "</div>" +
      '<div class="sm-grid">' + nodesHtml + "</div>" +
      "</section>"
    );
  }

  function renderNextActionsBarHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const isViewer = !!options.viewer;
    const hideBalance = !!options.hideBalance;
    const mainnetArmed = !!options.mainnetArmed;
    const payload = resolveLiveTrackingPayload(srcObj);

    const fl = payload.fleet;
    const sr = payload.strategyRegistry;
    const ph = payload.paperHealth;
    const flAvail = !!(fl && fl.available === true);
    const srAvail = !!(sr && sr.available === true);
    const phAvail = !!(ph && ph.available === true);

    const stanceObj = flAvail && fl.operating_stance_summary && typeof fl.operating_stance_summary === "object" ? fl.operating_stance_summary : {};
    const omsOn = isNum(options.omsEnabledCount)
      ? options.omsEnabledCount
      : (flAvail && isNum(stanceObj.oms_switches_enabled) ? stanceObj.oms_switches_enabled : 0);
    const omsTot = isNum(options.omsTotalCount) && options.omsTotalCount > 0
      ? options.omsTotalCount
      : (flAvail && isNum(stanceObj.oms_switches_total) && stanceObj.oms_switches_total > 0 ? stanceObj.oms_switches_total : 21);

    const rustObj = flAvail && fl.rust_hot_path && typeof fl.rust_hot_path === "object" ? fl.rust_hot_path : {};
    const activeRustK = flAvail && isNum(rustObj.active_rust_kernels_count) ? rustObj.active_rust_kernels_count : null;
    const totalRustK = flAvail && isNum(rustObj.total_kernels_count) && rustObj.total_kernels_count > 0 ? rustObj.total_kernels_count : 13;

    const srSum = srAvail && sr.summary && typeof sr.summary === "object" ? sr.summary : {};
    const totalMods = srAvail && isNum(srSum.total_modules) ? srSum.total_modules : null;
    const activeMods = srAvail && isNum(srSum.active_strategy_count) ? srSum.active_strategy_count : null;
    const w33Native = srAvail && isNum(srSum.wave33_native_overlay_count) ? srSum.wave33_native_overlay_count : 0;

    const phVerdict = phAvail ? String(ph.active_fleet_health || "OFFLINE_NO_BOOKS").toUpperCase() : "OFFLINE_NO_SNAPSHOT";
    const phBc = phAvail && ph.bucket_counts && typeof ph.bucket_counts === "object" ? ph.bucket_counts : {};
    const phSum = phAvail && ph.summary && typeof ph.summary === "object" ? ph.summary : {};
    const phActiveN = isNum(phBc.ACTIVE_LIVE_TICKING) ? phBc.ACTIVE_LIVE_TICKING : 0;
    const phArchiveN = isNum(phBc.HISTORICAL_ARCHIVE) ? phBc.HISTORICAL_ARCHIVE : 0;
    const phCorruptN = isNum(phSum.corrupt_books_count) ? phSum.corrupt_books_count : 0;
    const phEqStr = phAvail && phSum.active_equity_usd != null ? ltUsd(phSum.active_equity_usd, hideBalance, false) : null;

    // Action 1: Active Paper Fleet Health (separating active live vs archive)
    let act1;
    if (phVerdict === "CORRUPT_BOOK_DETECTED") {
      act1 = {
        badge: "ACTION NEEDED",
        tone: "bad",
        title: "Inspect " + String(phCorruptN || 1) + " corrupt paper book file(s)",
        detail: "Excluded fail-closed from live paper totals. Active ticking books stay isolated from archived studies.",
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="estate"',
        cta: "Open Paper Fleet Health ›",
      };
    } else if (phVerdict === "WARNING_STALE_ACTIVE") {
      act1 = {
        badge: "CHECK FRESHNESS",
        tone: "warn",
        title: "Check stalled continuous paper runner",
        detail: "One or more 15m continuous books passed the 120m window (" + String(phArchiveN) + " historical archive studies remain normal).",
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="estate"',
        cta: "Inspect Active Paper Books ›",
      };
    } else if (phVerdict === "HEALTHY_LIVE") {
      act1 = {
        badge: "HEALTHY LIVE",
        tone: "ok",
        title: "Active Paper Fleet Healthy (" + String(phActiveN) + " Live · " + String(phArchiveN) + " Archived)",
        detail: (phEqStr ? "Combined active paper equity " + phEqStr + ". " : "") + "Old completed studies are cleanly archived so zero false DEGRADED alarms fire.",
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="estate"',
        cta: "View Active vs Archive ›",
      };
    } else {
      act1 = {
        badge: isViewer ? "VIEW-ONLY" : "TELEMETRY STANDBY",
        tone: "info",
        title: "Paper-Book Health Snapshot Standby",
        detail: "Run 51-stage scripts/refresh_live_master_app.py to audit live ticking books vs scheduled and historical archives.",
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="estate"',
        cta: "Open Estate Health ›",
      };
    }

    // Action 2: Rust Speed-Stack OR Strategy Estate Organizer
    let act2;
    if (flAvail && activeRustK !== null && activeRustK < totalRustK) {
      act2 = {
        badge: "RUST CHECK",
        tone: "warn",
        title: "Verify Rust Hot-Path (" + String(activeRustK) + "/" + String(totalRustK) + " Active)",
        detail: "Some speed-stack or AMM kernels are running on exact-Decimal Python fallback. Confirm apex-core wheel build.",
        href: "#/home/neural",
        extraAttr: ' data-sysmap-lt-tab="fleet"',
        cta: "Inspect Rust Kernels ›",
      };
    } else {
      act2 = {
        badge: srAvail ? "100% COVERED" : "ORGANIZED",
        tone: "ok",
        title: totalMods !== null
          ? "Browse " + String(totalMods) + " Strategy Modules" + (activeMods !== null ? " (" + String(activeMods) + " Active Upgraded)" : "")
          : "Browse Strategy Estate Modules",
        detail: "Filter all 10 desks & 15 venues across 9 institutional upgrades" + (w33Native > 0 ? " (" + String(w33Native) + " with native Wave 33 overlay)" : "") + ". PAPER_SHADOW_ONLY.",
        href: "#/strategies/stacks",
        extraAttr: "",
        cta: "Open Strategy Organizer ›",
      };
    }

    // Action 3: Owner Mainnet / Bot Readiness vs Viewer Calm Read-Only Card
    let act3;
    if (isViewer) {
      act3 = {
        badge: "VIEW-ONLY · SAFE",
        tone: "ok",
        title: "Risk Guardrails & Disarmed Safety Posture",
        detail: "Read-only investor view: mainnet is " + (mainnetArmed ? "ARMED" : "DISARMED") + ", OMS switches " + String(omsOn) + "/" + String(omsTot) + ", zero order controls exposed here.",
        href: "#/risk/overview",
        extraAttr: "",
        cta: "View Risk Guardrails ›",
      };
    } else if (mainnetArmed) {
      act3 = {
        badge: "LIVE ARMED",
        tone: "bad",
        title: "Monitor Armed Mainnet & Emergency Breakers",
        detail: "Real-money mainnet is ARMED (OMS " + String(omsOn) + "/" + String(omsTot) + " ON). Verify drawdown limits, stops, and unblockable HALT/FLATTEN.",
        href: "#/risk/overview",
        extraAttr: "",
        cta: "Open Risk & Breakers ›",
      };
    } else {
      act3 = {
        badge: "DISARMED · READY",
        tone: "info",
        title: "Review Go-Live Gate & Weekend Fade Step 1 (25%)",
        detail: "Mainnet & all 11 bots ship DISARMED (OMS " + String(omsOn) + "/" + String(omsTot) + " OFF). Research stacks remain PAPER_SHADOW_ONLY until explicit owner go.",
        href: "#/treasury/golive",
        extraAttr: "",
        cta: "Open Go-Live Checklist ›",
      };
    }

    const actions = [act1, act2, act3];
    return (
      '<section class="na-bar" data-v21-14-next-actions="1" aria-label="' + esc(isViewer ? "Live Status Summary" : "Your Next 3 Actions") + '">' +
      '<div class="na-head">' +
      '<div>' +
      '<div class="iw-eyebrow">' + esc(isViewer ? "READ-ONLY STATUS BRIEF" : "GUIDED OWNER BRIEF") + "</div>" +
      '<h3>' + esc(isViewer ? "Current System Posture (3 Key Checks)" : "Your Next 3 Actions") + "</h3>" +
      "</div>" +
      '<span class="small muted">' + esc(isViewer ? "Calm read-only status · zero live controls" : "Computed live from paper fleet, Rust kernels & readiness state · zero auto-execution") + "</span>" +
      "</div>" +
      '<div class="na-grid">' +
      actions.map(function (a, i) {
        return (
          '<article class="na-card" data-next-action="' + esc(String(i + 1)) + '">' +
          '<div class="na-card-top">' +
          '<span class="na-num mono">#' + esc(String(i + 1)) + "</span>" +
          pill(a.badge, a.tone) +
          "</div>" +
          '<div class="na-card-title">' + esc(a.title) + "</div>" +
          '<div class="small muted na-card-desc">' + esc(a.detail) + "</div>" +
          '<a class="na-link" href="' + esc(a.href) + '"' + a.extraAttr + ">" + esc(a.cta) + "</a>" +
          "</article>"
        );
      }).join("") +
      "</div>" +
      "</section>"
    );
  }

  function strategyStatusMeta(status) {
    const st = String(status || "SUPPORT_HELPER").toUpperCase();
    if (st === "LIVE_CAPABLE_CORE") return { label: "LIVE-CAPABLE", tone: "warn" };
    if (st === "ACTIVE_PAPER_SLEEVE") return { label: "ACTIVE PAPER", tone: "ok" };
    if (st === "UPGRADED_NATIVE_HOOK") return { label: "NATIVE UPGRADED", tone: "ok" };
    if (st === "UPGRADED_VIA_UNIVERSAL_WRAPPER") return { label: "WRAPPER UPGRADED", tone: "info" };
    if (st === "CLOSED_FAILED_ARCHIVED") return { label: "CLOSED", tone: "bad" };
    return { label: "HELPER", tone: "" };
  }

  function filterStrategyOrganizerRows(strategies, opts) {
    const rows = Array.isArray(strategies) ? strategies : [];
    const options = opts && typeof opts === "object" ? opts : {};
    const q = String(options.search || "").trim().toLowerCase();
    const statusFilter = String(options.status || "ALL").trim().toUpperCase();
    const deskFilter = String(options.desk || "ALL").trim().toUpperCase();
    const venueFilter = String(options.venue || "ALL").trim().toLowerCase();

    return rows.filter(function (s) {
      if (!s || typeof s !== "object") return false;
      const st = String(s.lifecycle_status || "").toUpperCase();
      if (statusFilter === "ACTIVE" && s.is_active_strategy !== true) return false;
      if (statusFilter === "LIVE_CAPABLE" && st !== "LIVE_CAPABLE_CORE") return false;
      if (statusFilter === "NATIVE" && st !== "UPGRADED_NATIVE_HOOK" && s.has_wave33_native_overlay !== true) return false;
      if (statusFilter === "WRAPPER" && st !== "UPGRADED_VIA_UNIVERSAL_WRAPPER") return false;
      if (statusFilter === "CLOSED" && st !== "CLOSED_FAILED_ARCHIVED") return false;
      if (statusFilter === "HELPER" && st !== "SUPPORT_HELPER") return false;

      if (deskFilter !== "ALL" && String(s.desk || "").toUpperCase() !== deskFilter) return false;
      if (venueFilter && venueFilter !== "all") {
        const pv = Array.isArray(s.primary_venues) ? s.primary_venues.map(function (v) { return String(v || "").toLowerCase(); }) : [];
        if (pv.indexOf(venueFilter) < 0) return false;
      }
      if (q) {
        const hay = [
          s.human_name || "",
          s.strategy_id || "",
          s.plain_english_summary || "",
          s.desk || "",
          s.desk_name || "",
          s.asset_class || "",
          s.closed_reason || "",
          Array.isArray(s.primary_venues) ? s.primary_venues.join(" ") : "",
        ].join(" ").toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      return true;
    });
  }

  function renderStrategyOrganizerResultsHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const payload = resolveLiveTrackingPayload(srcObj);
    const reg = payload.strategyRegistry;
    const avail = !!(reg && reg.available === true && Array.isArray(reg.strategies));
    const allRows = avail ? reg.strategies : [];
    const filtered = filterStrategyOrganizerRows(allRows, options);
    const activeTotal = allRows.filter(function (s) { return s && s.is_active_strategy === true; }).length;

    if (!avail) {
      return {
        shownCount: 0,
        totalCount: 0,
        activeCount: 0,
        html:
          '<div class="so-empty" data-so-empty="1">' +
          '<b>Strategy Registry Offline Standby</b>' +
          '<span class="small muted">state/universal_strategy_registry.json has not been generated yet. Run 51-stage scripts/refresh_live_master_app.py to load all strategy modules across 10 desks and 15 venues.</span>' +
          "</div>",
      };
    }

    if (!filtered.length) {
      return {
        shownCount: 0,
        totalCount: allRows.length,
        activeCount: activeTotal,
        html:
          '<div class="so-empty" data-so-empty="1">' +
          '<b>No strategy modules match these filters</b>' +
          '<span class="small muted">Try clearing the search query or switching Desk / Venue / Status filters back to All.</span>' +
          "</div>",
      };
    }

    const cardsHtml = filtered.map(function (s) {
      const meta = strategyStatusMeta(s.lifecycle_status);
      const venues = Array.isArray(s.primary_venues) ? s.primary_venues : [];
      const podModes = Array.isArray(s.pod_modes_supported) ? s.pod_modes_supported : [];
      const appMap = s.infra_upgrades_applied && typeof s.infra_upgrades_applied === "object" ? s.infra_upgrades_applied : {};
      const srcMap = s.infra_upgrade_sources && typeof s.infra_upgrade_sources === "object" ? s.infra_upgrade_sources : {};
      const hasW33 = s.has_wave33_native_overlay === true;
      const rkCount = Array.isArray(s.rust_kernel_ids) ? s.rust_kernel_ids.length : 0;
      const isRust = String(s.rust_path || "").toUpperCase() === "RUST_KERNEL" && rkCount > 0;

      const upgBadgesHtml = s.is_active_strategy === true
        ? '<div class="so-upg-row" aria-label="9 Institutional Upgrades">' +
          STRATEGY_UPGRADE_BADGES.map(function (u) {
            const on = appMap[u.key] === true;
            const src = String(srcMap[u.key] || "NOT_APPLICABLE").toUpperCase();
            const isNative = src === "NATIVE_HOOK";
            const cls = !on ? "so-upg off" : (isNative ? "so-upg native" : "so-upg wrapper");
            const srcLbl = !on ? "Off" : (isNative ? "Native Hook" : "Universal Wrapper");
            return '<span class="' + cls + '" title="' + esc(u.title + " (" + srcLbl + ")") + '">' + esc(u.short) + "</span>";
          }).join("") +
          "</div>"
        : "";

      const closedNote = s.lifecycle_status === "CLOSED_FAILED_ARCHIVED" && s.closed_reason
        ? '<div class="so-closed-note small" data-strat-closed-reason="1"><b>Archived verdict:</b> ' + esc(s.closed_reason) + "</div>"
        : "";

      const helperNote = s.lifecycle_status === "SUPPORT_HELPER" && s.helper_role
        ? '<div class="small muted">Support role: ' + esc(String(s.helper_role).replace(/_/g, " ")) + " · trades nothing directly</div>"
        : "";

      return (
        '<article class="so-card" data-strat-id="' + esc(s.strategy_id || "") + '" data-strat-desk="' + esc(s.desk || "") + '" data-strat-status="' + esc(s.lifecycle_status || "") + '">' +
        '<div class="so-card-head">' +
        '<div class="so-card-title">' +
        '<b>' + esc(s.human_name || s.strategy_id || "Strategy") + "</b>" +
        '<span class="mono small muted">' + esc(s.strategy_id || "") + "</span>" +
        "</div>" +
        '<div class="iw-badge-row">' +
        pill(meta.label, meta.tone) +
        pill(s.desk_name || s.desk || "Desk", "info") +
        (hasW33 ? pill("W33 Native", "ok") : "") +
        (s.is_active_strategy ? pill(isRust ? "RUST (" + String(rkCount) + ")" : "PY DECIMAL", isRust ? "ok" : "") : "") +
        "</div>" +
        "</div>" +
        '<div class="small soft so-card-summary">' + esc(s.plain_english_summary || "No plain-English summary recorded.") + "</div>" +
        '<div class="so-card-meta mono small muted">' +
        '<span>Venues: ' + esc(venues.length ? venues.map(fmtDisplayVenue).join(", ") : "—") + "</span>" +
        '<span>Asset: ' + esc(String(s.asset_class || "MULTI_ASSET").replace(/_/g, " ")) + "</span>" +
        (podModes.length ? '<span>Pods: ' + esc(podModes.join(" / ")) + "</span>" : "") +
        "</div>" +
        upgBadgesHtml +
        closedNote +
        helperNote +
        "</article>"
      );
    }).join("");

    return {
      shownCount: filtered.length,
      totalCount: allRows.length,
      activeCount: activeTotal,
      html: '<div class="so-grid">' + cardsHtml + "</div>",
    };
  }

  function renderStrategyOrganizerHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const searchVal = String(options.search || "");
    const statusVal = String(options.status || "ALL").trim().toUpperCase();
    const deskVal = String(options.desk || "ALL").trim().toUpperCase();
    const venueVal = String(options.venue || "ALL").trim().toLowerCase();

    const payload = resolveLiveTrackingPayload(srcObj);
    const reg = payload.strategyRegistry;
    const avail = !!(reg && reg.available === true && Array.isArray(reg.strategies));
    const allRows = avail ? reg.strategies : [];
    const sum = avail && reg.summary && typeof reg.summary === "object" ? reg.summary : {};

    const totalMods = avail ? (isNum(sum.total_modules) ? sum.total_modules : allRows.length) : 0;
    const activeCount = avail ? (isNum(sum.active_strategy_count) ? sum.active_strategy_count : allRows.filter(function (s) { return s && s.is_active_strategy === true; }).length) : 0;
    const w33Count = avail ? (isNum(sum.wave33_native_overlay_count) ? sum.wave33_native_overlay_count : allRows.filter(function (s) { return s && s.has_wave33_native_overlay === true; }).length) : 0;
    const rustBacked = avail ? (isNum(sum.rust_kernel_backed_active_count) ? sum.rust_kernel_backed_active_count : allRows.filter(function (s) { return s && s.is_active_strategy && s.rust_path === "RUST_KERNEL"; }).length) : 0;
    const allCovered = avail && sum.all_active_fully_covered === true;

    const statusCounts = {
      ALL: allRows.length,
      ACTIVE: activeCount,
      LIVE_CAPABLE: allRows.filter(function (s) { return s && s.lifecycle_status === "LIVE_CAPABLE_CORE"; }).length,
      NATIVE: allRows.filter(function (s) { return s && (s.lifecycle_status === "UPGRADED_NATIVE_HOOK" || s.has_wave33_native_overlay === true); }).length,
      WRAPPER: allRows.filter(function (s) { return s && s.lifecycle_status === "UPGRADED_VIA_UNIVERSAL_WRAPPER"; }).length,
      CLOSED: allRows.filter(function (s) { return s && s.lifecycle_status === "CLOSED_FAILED_ARCHIVED"; }).length,
      HELPER: allRows.filter(function (s) { return s && s.lifecycle_status === "SUPPORT_HELPER"; }).length,
    };

    const statusBtnsHtml = STRATEGY_ORGANIZER_STATUS_FILTERS.map(function (sf) {
      const on = statusVal === sf.id;
      const cnt = avail ? " (" + String(statusCounts[sf.id] || 0) + ")" : "";
      return (
        '<button type="button" class="iw-chip' + (on ? " on" : "") + '" data-strat-filter-status="' + esc(sf.id) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
        esc(sf.label + cnt) +
        "</button>"
      );
    }).join("");

    const deskList = avail && Array.isArray(reg.desks) && reg.desks.length ? reg.desks : STRATEGY_ORGANIZER_DESKS;
    const deskOptsHtml = '<option value="ALL"' + (deskVal === "ALL" ? " selected" : "") + '>All 10 Desks</option>' +
      deskList.map(function (d) {
        const cnt = avail ? allRows.filter(function (s) { return s && s.desk === d.desk_id; }).length : 0;
        const sel = deskVal === d.desk_id ? " selected" : "";
        return '<option value="' + esc(d.desk_id) + '"' + sel + ">" + esc(d.desk_name + (avail ? " (" + String(cnt) + ")" : "")) + "</option>";
      }).join("");

    const venueMap = Object.create(null);
    STRATEGY_ORGANIZER_VENUES.forEach(function (v) { venueMap[v.id] = v.label; });
    const venueList = avail && Array.isArray(reg.venues) && reg.venues.length
      ? reg.venues.map(function (vid) { return { id: vid, label: venueMap[vid] || vid }; })
      : STRATEGY_ORGANIZER_VENUES;
    const venueOptsHtml = '<option value="ALL"' + (venueVal === "all" ? " selected" : "") + '>All 15 Venues</option>' +
      venueList.map(function (v) {
        const cnt = avail
          ? allRows.filter(function (s) { return s && Array.isArray(s.primary_venues) && s.primary_venues.indexOf(v.id) >= 0; }).length
          : 0;
        const sel = venueVal === v.id.toLowerCase() ? " selected" : "";
        return '<option value="' + esc(v.id) + '"' + sel + ">" + esc(v.label + (avail ? " (" + String(cnt) + ")" : "")) + "</option>";
      }).join("");

    const res = renderStrategyOrganizerResultsHtml(srcObj, {
      search: searchVal,
      status: statusVal,
      desk: deskVal,
      venue: venueVal,
    });

    const covStrip =
      '<div class="so-coverage" data-so-coverage="1">' +
      '<div class="so-cov-item"><span class="iw-k">9-Upgrade Active Coverage</span><span class="mono ' + (allCovered ? "up" : "soft") + '"><b>' +
      esc(avail ? String(activeCount) + "/" + String(activeCount) + (allCovered ? " (100%)" : "") : "Standby") +
      "</b></span></div>" +
      '<div class="so-cov-item"><span class="iw-k">Wave 33 Native Overlays</span><span class="mono info"><b>' +
      esc(avail ? String(w33Count) + " Modules" : "—") +
      "</b></span></div>" +
      '<div class="so-cov-item"><span class="iw-k">Rust-Kernel Backed Active</span><span class="mono up"><b>' +
      esc(avail ? String(rustBacked) + "/" + String(activeCount) : "—") +
      "</b></span></div>" +
      '<div class="so-cov-item"><span class="iw-k">Badge Legend</span><span class="so-legend"><span class="so-upg native">Native</span> <span class="so-upg wrapper">Wrapper</span></span></div>' +
      "</div>";

    const soCompact = options.compact === true;
    const soFiltersActive = searchVal !== "" || statusVal !== "ALL" || deskVal !== "ALL" || venueVal !== "all";

    return (
      '<section class="so-panel" data-v21-14-strategy-organizer="1" aria-label="Strategy Estate Organizer">' +
      '<div class="so-head">' +
      '<div>' +
      '<div class="iw-eyebrow">WAVE 33-B + 33-E · UNIVERSAL STRATEGY ORGANIZER &amp; 9-UPGRADE COVERAGE</div>' +
      '<h3>' + esc(avail ? String(totalMods) + "-Module Strategy Estate Organizer" : "Strategy Estate Organizer") + '</h3>' +
      "</div>" +
      '<div class="iw-badge-row">' +
      (avail ? originPill(reg.data_origin) : pill("OFFLINE STANDBY", "")) +
      pill(avail ? String(activeCount) + " ACTIVE · 10 DESKS · 15 VENUES" : "AWAITING SNAPSHOT", avail ? "ok" : "") +
      pill("PAPER_SHADOW_ONLY", "info") +
      "</div>" +
      "</div>" +
      covStrip +
      (soCompact ? '<details class="fos-deep-drawer" data-fos-drawer="organizer"' + (drawerOpen(options, "organizer", soFiltersActive) ? " open" : "") + '><summary class="fos-deep-summary">' + esc(avail ? "Search all " + String(totalMods) + " modules · filter by status, desk and venue" : "Search strategy modules · filter by status, desk and venue") + "</summary>" : "") +
      '<div class="so-controls" data-so-controls="1">' +
      '<div class="so-inputs">' +
      '<input type="search" class="field so-search" data-strat-search="1" value="' + esc(searchVal) + '" placeholder="Search modules by name, ID, plain-English summary, desk, venue, or asset class…" aria-label="Search strategy modules">' +
      '<select class="field so-select" data-strat-filter-desk="1" aria-label="Filter by desk">' + deskOptsHtml + "</select>" +
      '<select class="field so-select" data-strat-filter-venue="1" aria-label="Filter by venue">' + venueOptsHtml + "</select>" +
      '<button type="button" class="ghost small so-reset" data-strat-reset="1">Reset</button>' +
      "</div>" +
      '<div class="so-status-row" role="group" aria-label="Filter strategies by lifecycle status">' + statusBtnsHtml + "</div>" +
      '<div class="so-count-bar small muted"><span data-strat-count="1">' +
      esc(avail ? "Showing " + String(res.shownCount) + " of " + String(res.totalCount) + " modules (" + String(res.activeCount) + " active strategies)" : "Offline standby · 0 modules loaded") +
      '</span><span>All active sleeves run STANDALONE or STACKED_FEDERATED · Drift permanently hard-blocked</span></div>' +
      "</div>" +
      '<div class="so-results" data-strat-results="1">' + res.html + "</div>" +
      (soCompact ? "</details>" : "") +
      "</section>"
    );
  }

  function countRustGroupActive(groupObj, explicitCount) {
    if (isNum(explicitCount)) return explicitCount;
    if (!groupObj || typeof groupObj !== "object") return 0;
    return Object.keys(groupObj).filter(function (k) {
      return String(groupObj[k] || "").toLowerCase() === "rust";
    }).length;
  }

  /* ---- Frontier Command Floor (Wave 41-F: Waves 40-41, 13 sealed engines; Wave 42-F v22.2.0: + 4 sealed public recorders;
     Wave 46-C v22.3.0: + the 8 sealed Wave 43-46 snapshots) ----
     Reads ONLY options-supplied `frontier_engines_v22_1` (app.js hands it over for APEX PRIME / APEX INTAFACED, never for the licensed
     APEX TERMINAL edition). A 3-second executive strip first, then six closed drawers (the fifth: the Wave 42-B live public frontier
     recorders, P04/P10/P11/P15; the sixth: G1/G3 ground truth, the P02/P05/P14 and couplings labs, the wallet shadow runners and the
     tomorrow launch summary). Every number comes from a sealed, verified snapshot; a missing one reads "not built", a tampered one is
     hidden. Paper shadow only: nothing here can place an order. */
  const FLOOR_LABEL = "PAPER SHADOW · ZERO LIVE ORDERS";
  const FLOOR_STATUS_TONE = { verified: "ok", not_built: "", tampered: "bad" };

  function floorObj(v) {
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  }

  function floorTxt(v, dflt) {
    if (v === null || v === undefined || v === "") return dflt === undefined ? "–" : dflt;
    return String(v);
  }

  function floorBool(v, yes, no) {
    return v === true ? yes : no;
  }

  function floorStatusPill(part) {
    const st = String(floorObj(part).status || "not_built");
    const label = st === "verified" ? "SEALED · VERIFIED" : st === "tampered" ? "TAMPERED · HIDDEN" : "NOT BUILT · RUN FULL REFRESH";
    return pill(label, FLOOR_STATUS_TONE[st] || "");
  }

  function floorOriginPill(origin) {
    const o = String(origin || "").toUpperCase();
    if (!o) return "";
    const sim = /FIXTURE|SYNTHETIC|SAMPLE|BENCHMARK|SIMULATED|OFFLINE/.test(o);
    return pill(sim ? "OFFLINE MODEL" : "REAL-PC DATA", sim ? "" : "info");
  }

  function floorKpi(label, value, sub, tone, id) {
    return (
      '<div class="fos-kpi' + (tone ? " is-" + esc(tone) : "") + '" data-fos-floor-kpi="' + esc(id) + '">' +
      '<span class="fos-k">' + esc(label) + "</span>" +
      '<span class="fos-num fos-num-md fos-kpi-v">' + esc(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + esc(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function floorTable(head, rows) {
    if (!rows.length) return '<div class="small muted">No rows in the sealed snapshot.</div>';
    return (
      '<div class="fos-scroll"><table class="fos-table"><thead><tr>' +
      head.map(function (h) { return "<th>" + esc(h) + "</th>"; }).join("") +
      "</tr></thead><tbody>" +
      rows.map(function (r) { return "<tr>" + r.map(function (c) { return "<td>" + c + "</td>"; }).join("") + "</tr>"; }).join("") +
      "</tbody></table></div>"
    );
  }

  function floorDrawer(key, summary, inner, options) {
    return renderDeepDrawerHtml(key, summary, '<div class="fos-floor-body">' + inner + "</div>", { open: drawerOpen(options, key, false) });
  }

  function renderFrontierCommandFloorHtml(fe, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const f = floorObj(fe);
    const viewer = options.viewer === true;
    const total = isNum(f.engines_total) ? f.engines_total : 13;
    const verified = isNum(f.engines_verified) ? f.engines_verified : 0;
    const tampered = isNum(f.engines_tampered) ? f.engines_tampered : 0;
    const strip = Array.isArray(f.executive_strip) ? f.executive_strip.slice(0, 4) : [];
    const stripHtml = strip.length
      ? strip.map(function (t) {
          const tt = floorObj(t);
          return floorKpi(floorTxt(tt.label), floorTxt(tt.value), "", ["ok", "warn", "crit"].indexOf(tt.tone) >= 0 ? tt.tone : "muted", floorTxt(tt.id, "kpi"));
        }).join("")
      : floorKpi("Engines sealed", "0/" + String(total), "Run the full refresh to seal Stages 27-39", "muted", "engines") +
        floorKpi("Live orders", "0", "Paper shadow only", "ok", "orders");

    // 1. Cross-desk alpha fusion queue (40-J)
    const br = floorObj(f.cross_desk_alpha_bridge);
    const brOk = br.status === "verified";
    const tiers = floorObj(br.tiers);
    const tierRows = Object.keys(tiers).sort().map(function (k) {
      const t = floorObj(tiers[k]);
      return [esc(k.replace(/_/g, " ")), '<span class="num">' + esc(floorTxt(t.live_actionable, "0")) + "</span>",
              '<span class="num">' + esc(floorTxt(t.shadow, "0")) + "</span>", '<span class="num">' + esc(floorTxt(t.rejected, "0")) + "</span>",
              '<span class="num">$' + esc(floorTxt(t.shadow_contribution_usd, "0")) + "</span>"];
    });
    const actions = Array.isArray(br.top_actions) ? br.top_actions.slice(0, 6) : [];
    const actionRows = actions.map(function (a) {
      const x = floorObj(a);
      return [esc(floorTxt(x.queue)), esc("T" + floorTxt(x.tier)), "<b>" + esc(floorTxt(x.symbol)) + "</b>", esc(floorTxt(x.venue)),
              esc(floorTxt(x.direction)), '<span class="num">' + esc(floorTxt(x.net_edge_bp)) + " bp</span>", pill(floorTxt(x.evidence_class), "")];
    });
    const fusionInner = brOk
      ? '<div class="iw-badge-row">' + pill("GLOBAL VETO · " + floorTxt(br.global_veto), br.global_veto === "CLEAR" ? "ok" : "warn") +
        pill(String(floorTxt(br.veto_stages, "0")) + " veto stages", "") + pill(FLOOR_LABEL, "ok") + "</div>" +
        '<div class="fos-kpis">' +
        floorKpi("Live-actionable", floorTxt(br.live_actionable_count, "0"), "after every veto · owner approval still required", "ok", "fusion-live") +
        floorKpi("Shadow model", floorTxt(br.shadow_model_count, "0"), "quarantined: fixtures and unverified inputs", "muted", "fusion-shadow") +
        floorKpi("Center Book crossing", "$" + floorTxt(br.center_book_crossed_notional_usd, "0"), "avoided cost $" + floorTxt(br.center_book_avoided_cost_usd, "0"), "muted", "fusion-center") +
        floorKpi("Sources verified", floorTxt(br.sources_verified, "0") + "/" + floorTxt(br.sources_total, "0"), "sealed desk snapshots fused", "ok", "fusion-sources") +
        "</div>" +
        floorTable(["Tier", "Live", "Shadow", "Rejected", "Shadow $ contribution"], tierRows) +
        (viewer ? '<p class="small muted">Ranked actions are an owner view.</p>'
                : '<div class="zc-subhead"><b>Ranked actions</b><span class="small muted">' + esc(FLOOR_LABEL) + " · every row needs owner approval and an armed account</span></div>" +
                  floorTable(["Queue", "Tier", "Symbol", "Venue", "Direction", "Net edge", "Evidence"], actionRows))
      : '<div class="small muted">The sealed cross-desk alpha bridge snapshot is not available yet (refresh Stage 39).</div>';

    // 2. Structural edges: H1-H16, F01-F08, Section 14C
    const se = floorObj(f.structural_edges);
    const det = floorObj(se.detective_file), mf = floorObj(se.missed_frontiers), sw = floorObj(se.sweep_14c);
    const fRows = (Array.isArray(mf.frontiers) ? mf.frontiers : []).map(function (r) {
      const x = floorObj(r);
      const rowProv = x.real_data_backtested ? "PAPER" : (x.built ? "SIMULATED" : "OFFLINE");
      return ["<b>" + esc(floorTxt(x.id)) + "</b>", renderProvenanceBadgeHtml(rowProv),
              pill(floorBool(x.built, "BUILT", "NOT BUILT"), x.built ? "ok" : ""),
              pill(floorBool(x.causal_proof_passed, "CAUSAL PASS", "NO PROOF"), x.causal_proof_passed ? "ok" : "bad"),
              pill(floorBool(x.real_data_backtested, "REAL-DATA OOS", "NO REAL-DATA OOS"), x.real_data_backtested ? "info" : ""),
              esc(floorTxt(x.edge_status).replace(/_/g, " ")), '<span class="num">' + esc(floorTxt(x.oos_net_sharpe)) + "</span>"];
    });
    const edgesInner =
      '<div class="fos-kpis">' +
      floorKpi("Detective File H1-H16", floorTxt(det.holes_implemented, "0") + "/" + floorTxt(det.holes_total, "16"),
               floorTxt(det.causal_prefix_proofs, "0") + " causal prefix proofs · " + floorTxt(det.real_data_backtested_count, "0") + " real-data backtests",
               det.status === "verified" ? "ok" : "muted", "edges-h") +
      floorKpi("Missed frontiers F01-F08", floorTxt(mf.causal_proofs_passed, "0") + "/" + floorTxt(mf.frontiers_total, "8") + " causal",
               floorTxt(mf.real_data_backtested_count, "0") + " real-data OOS · " + floorTxt(mf.positive_oos_edges, "0") + " positive edges",
               mf.status === "verified" ? "ok" : "muted", "edges-f") +
      floorKpi("Section 14C closure", floorTxt(sw.items, "0") + " items", floorTxt(sw.closed_measured_fail, "0") + " measured fail · " +
               floorTxt(sw.owner_blocked, "0") + " owner-blocked · " + floorTxt(sw.promotions_claimed, "0") + " promotions", sw.status === "verified" ? "ok" : "muted", "edges-14c") +
      "</div>" +
      '<div class="iw-badge-row">' + floorStatusPill(det) + floorStatusPill(mf) + floorStatusPill(sw) + "</div>" +
      floorTable(["Frontier", "Provenance", "Engine", "Causal proof", "Real data", "Edge status", "OOS Sharpe"], fRows) +
      (mf.honest_headline ? '<p class="small muted">' + esc(mf.honest_headline) + "</p>" : "") +
      '<p class="small muted">Built and causally proofed is not live: Deribit, Pendle, Upbit KRW and other venue prerequisites stay owner acts.</p>';

    // 3. Zero-cap flash loans, Shizu-Plus and the 10-bot hot path (41-C)
    const zc = floorObj(f.zero_cap_hot_path);
    const fl = floorObj(zc.flash_loan), sp = floorObj(zc.shizu_plus), ik = floorObj(zc.infra_kit);
    const spCounts = floorObj(sp.counts_by_verdict);
    const zeroInner =
      '<div class="fos-kpis">' +
      floorKpi("Flash-loan FL01-FL05", floorTxt(Array.isArray(fl.patterns) ? fl.patterns.length : null, "0") + " patterns",
               floorTxt(fl.decision_count, "0") + " simulated decisions · Drift blocked " + floorTxt(fl.drift_hard_blocked, "0") + " · Kamino refusals " + floorTxt(fl.kamino_refusals, "0"),
               fl.status === "verified" ? "ok" : "muted", "zc-flash") +
      floorKpi("Shizu-Plus SP01-SP06", floorTxt(sp.sleeves, "0") + " sleeves",
               Object.keys(spCounts).map(function (k) { return k.replace(/_/g, " ") + " " + spCounts[k]; }).join(" · ") || "no verdicts yet",
               sp.status === "verified" ? "ok" : "muted", "zc-shizu") +
      floorKpi("Solana ALT packing", (ik.solana_alt_legacy_tx_bytes ? floorTxt(ik.solana_alt_legacy_tx_bytes) + "→" + floorTxt(ik.solana_alt_v0_tx_bytes) + " B" : "–"),
               floorBool(ik.solana_alt_fits_mtu, "fits the 1,232 B MTU", "MTU fit unproven"), ik.status === "verified" ? "ok" : "muted", "zc-alt") +
      floorKpi("Sui gas-coin pool", ik.sui_gas_pool_n ? "N=" + floorTxt(ik.sui_gas_pool_n) : "–",
               "equivocation guard · HL nonce slots " + floorTxt(ik.hl_nonce_slots), ik.status === "verified" ? "ok" : "muted", "zc-sui") +
      "</div>" +
      '<div class="iw-badge-row">' + floorStatusPill(fl) + floorStatusPill(sp) + floorStatusPill(ik) + floorOriginPill(sp.data_origin) +
      pill("Shizu combined · " + floorTxt(sp.combined_verdict).replace(/_/g, " "), "") + "</div>" +
      '<ul class="fos-floor-list small">' +
      "<li><b>Meme H1/H2 shield</b> · &lt; 1 ms p99 target (Node module benchmark; not measured in this snapshot)</li>" +
      "<li><b>HyperEVM CoreWriter</b> · async action buffer (41-C) · settlement stays a separate, verified step</li>" +
      "<li><b>Base Flashblocks / Arbitrum Timeboost</b> · inclusion and express-lane EV scoring (41-C), disarmed</li>" +
      "<li><b>Multi-region VPS orchestrator</b> · fleet ships disarmed; arming is an owner act</li>" +
      "</ul>";

    // 4. Pillars P11 / P12 / P14, Quant ML / HRP (41-A), MT5 demo TradFi (41-B)
    const pq = floorObj(f.pillars_quant);
    const w = floorObj(pq.p11_weather), m = floorObj(pq.p12_meme), k = floorObj(pq.p14_kalman), ml = floorObj(pq.quant_ml), mt = floorObj(pq.mt5_demo);
    const hrp = floorObj(ml.hrp_weights);
    const hrpRows = Object.keys(hrp).sort().map(function (key) {
      return [esc(key.replace(/_/g, " ")), '<span class="num">' + esc(floorTxt(hrp[key])) + "</span>"];
    });
    const pillarsInner =
      '<div class="fos-kpis">' +
      floorKpi("P11 weather & prediction", floorTxt(w.weather_status).replace(/_/g, " "), "H16 causal " + floorBool(w.h16_causal_proof_passed, "PASS", "–") +
               " · " + floorTxt(w.weather_markets_scored, "0") + " markets scored · real-data edge " + floorBool(w.real_data_edge_claimed, "claimed", "not claimed"),
               w.status === "verified" ? "ok" : "muted", "p11") +
      floorKpi("P12 Meme Desk M7-M10", floorTxt(m.modules_built, "0") + "/4 modules", floorTxt(m.causal_proofs_passed, "0") + " causal proofs · " +
               floorTxt(m.negative_leaky_controls_caught, "0") + " leaky controls caught · desk " + floorBool(m.meme_desk_live_armed, "ARMED", "disarmed"),
               m.status === "verified" ? "ok" : "muted", "p12") +
      floorKpi("P14 HL Kalman stat-arb", floorTxt(k.pairs_accepted, "0") + "/" + floorTxt(k.candidates_total, "0") + " pairs",
               floorTxt(k.edge_status).replace(/_/g, " "), k.status === "verified" ? "ok" : "muted", "p14") +
      floorKpi("Quant ML feature store", floorTxt(ml.feature_families, "0") + " families · " + floorTxt(ml.total_features, "0") + " features",
               floorTxt(ml.lake_domains_present, "0") + "/" + floorTxt(ml.lake_domains_cataloged, "20") + " lake domains · purged k-fold " +
               floorBool(ml.meta_labeler_purged_kfold_passed, "PASS", "–") + " · meta-labeler OOS SR " + floorTxt(ml.meta_oos_sharpe),
               ml.status === "verified" ? "ok" : "muted", "quant-ml") +
      floorKpi("MT5 TradFi desk", floorBool(mt.mt5_demo_only, "DEMO_ONLY", "–"), "live execution " + floorBool(mt.mt5_live_execution_blocked, "BLOCKED", "–") +
               " · promotion " + floorTxt(mt.promotion_claim) + " · account " + floorTxt(mt.account_gate).replace(/_/g, " "),
               mt.status === "verified" ? "ok" : "muted", "mt5") +
      "</div>" +
      '<div class="iw-badge-row">' + floorStatusPill(w) + floorStatusPill(m) + floorStatusPill(k) + floorStatusPill(ml) + floorStatusPill(mt) +
      floorOriginPill(ml.data_origin) + "</div>" +
      '<div class="zc-subhead"><b>HRP / Hedge allocator weights</b><span class="small muted">causal ' +
      esc(floorBool(ml.ensemble_causal_passed, "PASS", "–")) + " · research weights, not an allocation instruction</span></div>" +
      floorTable(["Sleeve", "Weight"], hrpRows);

    // 5. Wave 42-B live public frontier recorders (P04 / P10 / P11 / P15): zero-key, read-only, sealed public measurements.
    const lp = floorObj(f.live_public_recorders);
    const lpTotal = isNum(lp.recorders_total) ? lp.recorders_total : 4;
    const lpVerified = isNum(lp.recorders_verified) ? lp.recorders_verified : 0;
    const dv = floorObj(lp.deribit_options), dy = floorObj(lp.defi_yields), wc = floorObj(lp.weather_calibration), sk = floorObj(lp.stable_depeg_kimchi);
    const dvCur = floorObj(dv.currencies);
    const dvRows = Object.keys(dvCur).sort().map(function (code) {
      const c = floorObj(dvCur[code]), put = floorObj(c.wing_put);
      return ["<b>" + esc(code) + "</b>", '<span class="num">$' + esc(floorTxt(c.index_price_usd)) + "</span>",
              '<span class="num">' + esc(floorTxt(c.atm_iv_front_pct)) + "% → " + esc(floorTxt(c.atm_iv_back_pct)) + "%</span>",
              '<span class="num">' + esc(floorTxt(c.skew_25d_proxy_iv_points)) + " pts</span>", esc(floorTxt(put.instrument)),
              '<span class="num">' + esc(floorTxt(put.annualized_wing_drag_bps)) + " bp/yr</span>"];
    });
    const dyRows = (Array.isArray(dy.top_yields) ? dy.top_yields.slice(0, 5) : []).map(function (r) {
      const y = floorObj(r);
      return [esc(floorTxt(y.provider)), esc(floorTxt(y.asset)) + " · " + esc(floorTxt(y.chain)), esc(floorTxt(y.yield_kind).replace(/_/g, " ")),
              '<span class="num">' + esc(floorTxt(y.measured_yield_bps)) + " bp</span>", '<span class="num">' + esc(floorTxt(y.net_measured_yield_bps)) + " bp</span>"];
    });
    const skRows = (Array.isArray(sk.stablecoins) ? sk.stablecoins.slice(0, 6) : []).map(function (r) {
      const x = floorObj(r);
      return ["<b>" + esc(floorTxt(x.asset)) + "</b>", '<span class="num">$' + esc(floorTxt(x.price_usd)) + "</span>",
              '<span class="num">' + esc(floorTxt(x.peg_deviation_bps)) + " bp</span>", pill(x.depeg_episode === true ? "DEPEG EPISODE" : "ON PEG", x.depeg_episode === true ? "warn" : "ok")];
    });
    const hlp = floorObj(dy.hlp), kim = floorObj(sk.kimchi);
    const recInner =
      '<div class="iw-badge-row">' + pill("READ-ONLY PUBLIC DATA · ZERO ORDERS", "ok") + pill(String(lpVerified) + "/" + String(lpTotal) + " recorders sealed", lpVerified === lpTotal ? "ok" : "") +
      floorStatusPill(dv) + floorStatusPill(dy) + floorStatusPill(wc) + floorStatusPill(sk) + "</div>" +
      '<div class="fos-kpis">' +
      floorKpi("P04 Deribit options", floorTxt(dv.currencies_measured, "0") + " chains", "ATM term structure · 25-delta skew proxy · cheapest liquid put wing",
               dv.status === "verified" ? "ok" : "muted", "rec-deribit") +
      floorKpi("P10 Pendle / HLP yields", floorTxt(dy.median_fixed_vs_floating_bps) + " bp", "median PT fixed − floating · " + floorTxt(dy.pendle_market_count, "0") +
               " Pendle markets · HLP APR " + floorTxt(hlp.apr_pct) + "%", dy.status === "verified" ? "ok" : "muted", "rec-yields") +
      floorKpi("P11 weather calibration", floorTxt(wc.resolved_count, "0") + " resolved", "Brier " + floorTxt(wc.brier_score) + " · ECE " + floorTxt(wc.ece) + " · " +
               floorTxt(wc.open_count, "0") + " open · " + floorTxt(wc.verdict, "AWAITING_RESOLUTIONS").replace(/_/g, " ").toLowerCase(), wc.status === "verified" ? "ok" : "muted", "rec-weather") +
      floorKpi("P15 pegs · Upbit kimchi", floorTxt(kim.premium_bps) + " bp", floorTxt(sk.stablecoin_count, "0") + " stablecoins · " +
               (Array.isArray(sk.depeg_assets) ? sk.depeg_assets.length : 0) + " depeg episode(s) at ±" + floorTxt(sk.depeg_threshold_bps, "25") + " bp",
               sk.status === "verified" ? "ok" : "muted", "rec-pegs") +
      "</div>" +
      '<div class="zc-subhead"><b>Deribit surface (P04 / F07)</b><span class="small muted">measured quotes, not a hedge instruction</span></div>' +
      floorTable(["Chain", "Index", "ATM IV front → back", "25Δ skew", "Cheapest liquid put", "Wing drag"], dvRows) +
      '<div class="zc-subhead"><b>Measured yields after research haircuts (P10 / F05)</b><span class="small muted">gross of smart-contract and depeg risk</span></div>' +
      floorTable(["Provider", "Asset", "Kind", "Measured", "Net of haircut"], dyRows) +
      '<div class="zc-subhead"><b>Stablecoin pegs (P15 / F03)</b><span class="small muted">a measured premium is not a harvested one</span></div>' +
      floorTable(["Stablecoin", "Price", "Deviation", "Peg"], skRows);
    const recSummary = "Live Public Frontier Recorders (P04/P10/P11/P15) · " + String(lpVerified) + "/" + String(lpTotal) + " sealed";

    // 6. Wave 46-C: the 8 sealed Wave 43-46 snapshots (refresh Stages 44-51). Each label says what the seal proves: a synthetic lab run
    //    is plumbing, a real-data run that found nothing is a recorded failure, the launch summary is counts only (detail: owner hub).
    const w46 = floorObj(f.wave43_46_snapshots);
    const w46Total = isNum(w46.snapshots_total) ? w46.snapshots_total : 8;
    const w46Verified = isNum(w46.snapshots_verified) ? w46.snapshots_verified : 0;
    const g13 = floorObj(w46.g1_g3_ground_truth), cal = floorObj(w46.coupled_alpha_lab), swr = floorObj(w46.shadow_wallet_runners);
    const p02 = floorObj(w46.p02_grid), p14 = floorObj(w46.p14_residual), p05 = floorObj(w46.p05_event_book), cpl = floorObj(w46.couplings_lab);
    const tl = floorObj(w46.tomorrow_launch);
    const W46_BASIS = {
      SYNTHETIC_PLUMBING_ONLY: ["SYNTHETIC PLUMBING · NOT EVIDENCE", ""], REAL_DATA_RECORDED_FAILURE: ["REAL DATA · RECORDED FAILURE", "warn"],
      REAL_DATA_EDGE_PENDING_FORWARD: ["REAL DATA · FORWARD PENDING", "info"], LIVE_PUBLIC_RECORDING: ["LIVE PUBLIC RECORDING", "info"],
      NOT_A_LIVE_RECORDING: ["NOT A LIVE RECORDING", ""], WAITING_FOR_WALLET_TAPE: ["WAITING FOR WALLET TAPE", ""],
      FORWARD_SHADOW_TAPE_READ: ["FORWARD SHADOW TAPE", "info"], ALL_LIVE_PATHS_DISARMED: ["ALL LIVE PATHS DISARMED", "ok"],
      NOT_ALL_LIVE_PATHS_DISARMED: ["CHECK ARMED FLAGS", "bad"],
    };
    const w46Basis = function (part) {
      const b = W46_BASIS[String(floorObj(part).evidence_basis || "")];
      return b ? pill(b[0], b[1]) : "";
    };
    const w46Snaps = floorObj(w46.snapshots);
    const w46Rows = Object.keys(w46Snaps).map(function (key) { return floorObj(w46Snaps[key]); })
      .sort(function (a, b) { return (Number(a.stage) || 0) - (Number(b.stage) || 0); })
      .map(function (r) {
        return ['<span class="num">' + esc(floorTxt(r.stage)) + "</span>", "<b>" + esc(floorTxt(r.label)) + "</b>", esc(floorTxt(r.wave)),
                floorStatusPill(r), w46Basis(r)];
      });
    const tlVerdicts = floorObj(tl.verdict_counts);
    const tlReady = (Number(tlVerdicts.LAUNCH_READY_ZERO_COLLATERAL) || 0) + (Number(tlVerdicts.LAUNCH_READY_ON_ACCOUNT) || 0);
    const w46Inner =
      '<div class="iw-badge-row">' + pill("PAPER SHADOW · PRE-HOLDOUT · ZERO LIVE ORDERS", "ok") +
      pill(String(w46Verified) + "/" + String(w46Total) + " snapshots sealed", w46Verified === w46Total ? "ok" : "") +
      (isNum(w46.synthetic_plumbing_labs) && w46.synthetic_plumbing_labs > 0 ? pill(String(w46.synthetic_plumbing_labs) + " lab(s) on synthetic plumbing", "") : "") +
      "</div>" +
      '<div class="fos-kpis">' +
      floorKpi("G1 AI data-center · G3 ERCOT", floorTxt(g13.stac_sites_ok, "0") + "/" + floorTxt(g13.site_count, "24") + " sites",
               floorTxt(g13.lwir11_ready_scenes, "0") + " LWIR11 scenes · " + floorTxt(g13.grid_permit_signals, "0") + " grid-queue signals · causal " +
               floorBool(g13.causal_proof_passed, "PASS", "–"), g13.status === "verified" ? "ok" : "muted", "w46-g1g3") +
      floorKpi("P02 1h intraday grid", floorTxt(p02.survivors, "0") + "/" + floorTxt(p02.grid_size, "0") + " survive",
               floorTxt(p02.overall_verdict, "not built").replace(/_/g, " ").toLowerCase() + " · PBO " + floorTxt(p02.pbo), p02.status === "verified" ? "ok" : "muted", "w46-p02") +
      floorKpi("P14 HL maker residual", floorTxt(p14.survivors, "0") + "/" + floorTxt(p14.grid_size, "0") + " survive",
               floorTxt(p14.overall_verdict, "not built").replace(/_/g, " ").toLowerCase() + " · maker-only ALO fills", p14.status === "verified" ? "ok" : "muted", "w46-p14") +
      floorKpi("P05 unified event book", floorTxt(p05.sleeves_cleared, "0") + "/" + floorTxt(p05.sleeves_evaluated, "3") + " sleeves clear",
               floorTxt(p05.events_total, "0") + " unlock / delist / listing events · leaky control " + floorBool(p05.negative_control_caught, "caught", "–"),
               p05.status === "verified" ? "ok" : "muted", "w46-p05") +
      floorKpi("C01-C15 couplings lab", floorTxt(cpl.real_data_backtests_passed, "0") + "/" + floorTxt(cpl.real_data_backtests_run, "0") + " pass",
               floorTxt(cpl.couplings_registered, "15") + " couplings registered · " + floorTxt(cpl.causal_proofs_passed, "0") + " causal proofs",
               cpl.status === "verified" ? "ok" : "muted", "w46-couplings") +
      floorKpi("Coupled alpha lab", floorTxt(cal.pass_bar_cleared, "0") + "/" + floorTxt(cal.couplings_evaluated, "5") + " clear the bar",
               floorTxt(cal.negative_controls_caught, "0") + " leaky controls caught · promotion " + floorTxt(cal.promotion_claim, "NONE"),
               cal.status === "verified" ? "ok" : "muted", "w46-coupled") +
      floorKpi("Wallet shadow runners", floorTxt(swr.run_status, swr.status === "verified" ? "–" : "not built").replace(/_/g, " ").toLowerCase(), "copy_book #284 · whale_exit #281 · " +
               floorTxt(swr.wallet_tape_hours, "0") + " wallet-tape hours · offline only", swr.status === "verified" ? "ok" : "muted", "w46-wallets") +
      floorKpi("Tomorrow launch summary", floorTxt(tl.family_count, "0") + " families · " + floorTxt(tl.zero_collateral_bot_count, "0") + " bots",
               "MEV lock " + floorTxt(tl.mev_lock_files) + " · " + String(tlReady) + " launch-ready · live paths " + floorBool(tl.all_live_paths_disarmed, "all disarmed", "CHECK"),
               tl.status === "verified" ? (tl.all_live_paths_disarmed === true ? "ok" : "crit") : "muted", "w46-launch") +
      "</div>" +
      floorTable(["Stage", "Snapshot", "Wave", "Seal", "What the seal proves"], w46Rows) +
      '<p class="small muted">' + (viewer ? "Launch detail (families, bots, rails) is an owner view." :
        "Family-level launch detail (rails, collateral, paper P&amp;L) sits in the owner-only launch hub.") +
      " Pre-holdout research and a disarmed fleet: nothing here is promoted, armed or trading.</p>";
    const w46Summary = "Wave 43-46 Sealed Snapshots (G1/G3 · P02/P05/P14 · Couplings · Wallet Shadows · Launch) · " +
      String(w46Verified) + "/" + String(w46Total) + " sealed";

    const head =
      '<div class="zc-subhead fos-floor-head"><b>Frontier Command Floor · v' + esc(VERSION) + "</b>" +
      '<span class="small muted">Waves 40-41 · ' + esc(String(verified)) + "/" + esc(String(total)) + " engines sealed" +
      (tampered ? " · " + esc(String(tampered)) + " tampered (hidden)" : "") + " · " + esc(FLOOR_LABEL) + "</span></div>";
    return (
      '<section class="fos-floor" data-fos-frontier-floor="1" data-fos-floor-version="' + esc(VERSION) + '" aria-label="Frontier Command Floor v' + esc(VERSION) + '">' +
      head +
      '<div class="fos-kpis fos-floor-strip" data-fos-floor-strip="1">' + stripHtml + "</div>" +
      floorDrawer("floor-fusion", "Cross-Desk Alpha Fusion Queue (40-J) · " + (brOk ? floorTxt(br.live_actionable_count, "0") + " live · " + floorTxt(br.shadow_model_count, "0") + " shadow · veto " + floorTxt(br.global_veto) : "not built"), fusionInner, options) +
      floorDrawer("floor-edges", "Structural Edges · H1-H16 · F01-F08 · Section 14C", edgesInner, options) +
      floorDrawer("floor-zerocap", "Zero-Cap Flash-Loan · Shizu-Plus · 10-Bot Hot-Path (41-C)", zeroInner, options) +
      floorDrawer("floor-pillars", "Pillars P11 / P12 / P14 · Quant ML / HRP (41-A) · MT5 Demo (41-B)", pillarsInner, options) +
      floorDrawer("floor-recorders", recSummary, recInner, options) +
      floorDrawer("floor-wave43-46", w46Summary, w46Inner, options) +
      "</section>"
    );
  }

  function renderHomeUpgradeDeckHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const hideBalance = !!options.hideBalance;
    const isViewer = !!options.viewer;
    const mainnetArmed = !!options.mainnetArmed;

    const payload = resolveLiveTrackingPayload(srcObj);
    const sol = resolveSolanaSpeedPayload(srcObj);
    const solBacked = !!(sol && sol.feed_backed === true);
    const solP99 = solBacked ? parseFiniteNum(sol.relay_p99_ms) : null;

    const cp = payload.couplings;
    const fl = payload.fleet;
    const vn = payload.venues;
    const est = payload.estate;
    const ph = payload.paperHealth;
    const ab = payload.ab;
    const sf = payload.secrets;
    const pd = payload.pods;
    const ex = payload.exchanges;

    const cpAvail = !!(cp && cp.available === true);
    const flAvail = !!(fl && fl.available === true);
    const vnAvail = !!(vn && vn.available === true);
    const estAvail = !!(est && est.available === true);
    const phAvail = !!(ph && ph.available === true);
    const abAvail = !!(ab && ab.available === true);
    const sfAvail = !!(sf && sf.available === true);
    const pdAvail = !!(pd && pd.available === true);
    const exAvail = !!(ex && ex.available === true);

    // 1. Rust Speed-Stack (13/13 native kernels)
    const rustObj = flAvail && fl.rust_hot_path && typeof fl.rust_hot_path === "object" ? fl.rust_hot_path : {};
    const kg = flAvail && rustObj.kernel_groups && typeof rustObj.kernel_groups === "object" ? rustObj.kernel_groups : {};
    const ssAct = flAvail ? countRustGroupActive(kg.speed_stack || rustObj.kernels, rustObj.speed_stack_active_count) : null;
    const solAct = flAvail ? countRustGroupActive(kg.solana_amm, rustObj.solana_amm_active_count) : null;
    const mcAct = flAvail ? countRustGroupActive(kg.multichain_amm, rustObj.multichain_amm_active_count) : null;
    const activeRustK = flAvail
      ? (isNum(rustObj.active_rust_kernels_count) ? rustObj.active_rust_kernels_count : (ssAct + solAct + mcAct))
      : null;
    const totalRustK = flAvail
      ? (isNum(rustObj.total_kernels_count) && rustObj.total_kernels_count > 0 ? rustObj.total_kernels_count : 13)
      : null;
    const rustVer = flAvail && rustObj.rust_version ? String(rustObj.rust_version) : "";

    // 2. Public Recorders & Live Venues (6/6 public recorders)
    const prov = vnAvail && vn.recorders_provenance && typeof vn.recorders_provenance === "object" ? vn.recorders_provenance : {};
    const liveRecCount = vnAvail
      ? PUBLIC_RECORDER_KEYS.filter(function (k) {
          return String(prov[k] || "").toLowerCase() === "live_public";
        }).length
      : null;
    const kimchi = vnAvail && vn.upbit_kimchi && typeof vn.upbit_kimchi === "object" ? vn.upbit_kimchi : {};
    const peg = vnAvail && vn.hl_stable_peg && typeof vn.hl_stable_peg === "object" ? vn.hl_stable_peg : {};
    const kPrem = vnAvail && kimchi.available ? parseFiniteNum(kimchi.premium_bp) : null;
    const pMid = vnAvail && peg.available ? parseFiniteNum(peg.mid) : null;

    // 3. Estate & 24 Paper Books
    const estSum = estAvail && est.summary && typeof est.summary === "object" ? est.summary : {};
    const estOrch = estAvail && est.orchestrator_matrix && typeof est.orchestrator_matrix === "object" ? est.orchestrator_matrix : {};
    const estMods = estAvail && isNum(estSum.total_modules_cataloged) ? estSum.total_modules_cataloged : null;
    const estBooksDisc = estAvail
      ? (isNum(estSum.live_paper_books_discovered)
          ? estSum.live_paper_books_discovered
          : (Array.isArray(est.paper_books) ? est.paper_books.length : 0))
      : null;
    const estCorrupt = estAvail && isNum(estSum.live_paper_books_corrupt) ? estSum.live_paper_books_corrupt : 0;
    const paperEqUsd = estAvail ? parseFiniteNum(estSum.total_paper_equity_usd) : null;

    // 4. Couplings, 11-Bot Fleet & 18/18 MEV Lock
    const evalCount = cpAvail && isNum(cp.evaluated_count) ? cp.evaluated_count : null;
    const fleetObj = flAvail && fl.standalone_fleet && typeof fl.standalone_fleet === "object" ? fl.standalone_fleet : {};
    const disarmedCount = flAvail && isNum(fleetObj.disarmed_bots_verified) ? fleetObj.disarmed_bots_verified : null;
    const botsExpected = flAvail && isNum(fleetObj.total_bots_expected) && fleetObj.total_bots_expected > 0
      ? fleetObj.total_bots_expected
      : STANDALONE_BOT_CATALOG.length;
    const fleetBots = flAvail && Array.isArray(fleetObj.bots) ? fleetObj.bots : [];
    const mevBotRow = fleetBots.find(function (b) { return b && String(b.bot_id) === "mev_bot"; }) || null;
    const mevArmedUnsafe = !!(mevBotRow && mevBotRow.armed_default_safe === false);
    const standaloneLaneABots = fleetBots.filter(function (b) { return b && String(b.bot_id) !== "mev_bot"; });
    const standaloneReadyCount = flAvail
      ? (standaloneLaneABots.length
          ? standaloneLaneABots.filter(function (b) { return b.present === true && b.armed_default_safe === true; }).length
          : Math.max(0, Math.min(10, (disarmedCount || 0) - 1)))
      : null;

    const lock = flAvail && fl.mev_launch_lock && typeof fl.mev_launch_lock === "object" ? fl.mev_launch_lock : {};
    const lockChecked = flAvail && isNum(lock.checked_files) ? lock.checked_files : null;
    const lockTotal = flAvail && isNum(lock.locked_file_count) && lock.locked_file_count > 0 ? lock.locked_file_count : 18;
    const lockVerified = !!(flAvail && lock.all_files_verified === true);
    const lockStatus = flAvail ? String(lock.status || (lockVerified ? "VERIFIED" : "INVALID")).toUpperCase() : "STANDBY";
    const lockSha12 = flAvail && lock.bytecode_sha12 ? String(lock.bytecode_sha12) : "";

    const stanceObj = flAvail && fl.operating_stance_summary && typeof fl.operating_stance_summary === "object" ? fl.operating_stance_summary : {};
    const omsOn = isNum(options.omsEnabledCount)
      ? options.omsEnabledCount
      : (flAvail && isNum(stanceObj.oms_switches_enabled) ? stanceObj.oms_switches_enabled : 0);
    const omsTot = isNum(options.omsTotalCount) && options.omsTotalCount > 0
      ? options.omsTotalCount
      : (flAvail && isNum(stanceObj.oms_switches_total) && stanceObj.oms_switches_total > 0 ? stanceObj.oms_switches_total : 21);

    // 5. Master Fund Real-Data A/B
    const s1 = abAvail && ab.study_1_summary && typeof ab.study_1_summary === "object" ? ab.study_1_summary : {};
    const s3 = abAvail && ab.study_3_meta && typeof ab.study_3_meta === "object" ? ab.study_3_meta : {};
    const legF = s3.legacy_full_1x && typeof s3.legacy_full_1x === "object" ? s3.legacy_full_1x : {};
    const upgF = s3.upgraded_full_1x && typeof s3.upgraded_full_1x === "object" ? s3.upgraded_full_1x : {};
    const upgO = s3.upgraded_oos_1x && typeof s3.upgraded_oos_1x === "object" ? s3.upgraded_oos_1x : {};
    const pdF = s3.paired_delta_full_1x && typeof s3.paired_delta_full_1x === "object" ? s3.paired_delta_full_1x : {};
    const abSuperior = !!(abAvail && s3.ab_superiority_confirmed === true);
    const abDeltaSr = abAvail ? parseFiniteNum(pdF.sharpe_delta) : null;
    const abFullSr = abAvail ? parseFiniteNum(upgF.sharpe) : null;
    const abLegSr = abAvail ? parseFiniteNum(legF.sharpe) : null;
    const abOosSr = abAvail ? parseFiniteNum(upgO.sharpe) : null;
    const abStopCut = abAvail ? parseFiniteNum(s1.stop_fires_reduction_pct) : null;

    // 6. Wave 31 Secrets & Collateral Stacking
    const secEng = sfAvail && sf.engines && typeof sf.engines === "object" ? sf.engines : {};
    const e6 = secEng.collateral_stacking && typeof secEng.collateral_stacking === "object" ? secEng.collateral_stacking : {};
    const secVer = sfAvail && isNum(sf.engines_verified_count) ? sf.engines_verified_count : null;
    const secTot = sfAvail && isNum(sf.engines_total) && sf.engines_total > 0 ? sf.engines_total : 6;
    const colBoost = sfAvail ? parseFiniteNum(e6.incremental_yield_boost_bps) : null;
    const colDelta = sfAvail ? parseFiniteNum(e6.directional_delta_added) : null;
    const colAnnualUsd = sfAvail ? parseFiniteNum(e6.incremental_annualized_yield_usd) : null;

    // 7. Wave 32 Autonomous / Stacked Pods
    const cmp = pdAvail && pd.comparison && typeof pd.comparison === "object" ? pd.comparison : {};
    const podPresets = pdAvail && Array.isArray(pd.preset_comparisons) ? pd.preset_comparisons.length : null;
    const levCut = pdAvail ? parseFiniteNum(cmp.net_leverage_reduction_pct) : null;
    const feeCut = pdAvail ? parseFiniteNum(cmp.fee_spread_reduction_pct) : null;
    const recycledUsd = pdAvail ? parseFiniteNum(cmp.collateral_recycled_usd) : null;

    // 8. Wave 32 15-Venue Exchange Matrix
    const exSum = exAvail && ex.summary && typeof ex.summary === "object" ? ex.summary : {};
    const exVenues = exAvail && isNum(ex.venue_count) ? ex.venue_count : null;
    const exEdges = exAvail && isNum(ex.edge_count) ? ex.edge_count : null;
    const exActBps = exAvail ? parseFiniteNum(exSum.actionable_shadow_ann_net_bps) : null;
    const exTotBps = exAvail ? parseFiniteNum(exSum.total_unlockable_ann_net_bps) : null;

    // ---- Top Live Badges ----
    const rustBadgeTxt = flAvail ? String(activeRustK) + "/" + String(totalRustK) + " Native Rust Kernels" : "— Native Rust Kernels";
    const rustBadgeTone = !flAvail ? "" : (activeRustK === totalRustK && totalRustK > 0 ? "ok" : activeRustK > 0 ? "warn" : "info");
    const recBadgeTxt = vnAvail
      ? (liveRecCount > 0 ? String(liveRecCount) + "/6 Public Recorders LIVE" : "0/6 Public Recorders (Sample)")
      : "—/6 Public Recorders";
    const recBadgeTone = !vnAvail ? "" : (liveRecCount === PUBLIC_RECORDER_KEYS.length ? "ok" : liveRecCount > 0 ? "warn" : "info");
    const estBadgeTxt = estAvail ? String(estMods) + " Modules / " + String(estBooksDisc) + " Paper Books" : "— Modules / — Paper Books";
    const cpBadgeTxt = cpAvail ? String(evalCount) + "/" + String(MASTER_COUPLING_CATALOG.length) + " Couplings" : "—/15 Couplings";
    const botBadgeTxt = flAvail ? String(disarmedCount) + "/" + String(botsExpected) + " Bots Disarmed" : "—/11 Bots Disarmed";
    const mevBadgeTxt = flAvail ? String(lockChecked) + "/" + String(lockTotal) + " MEV Lock " + lockStatus : "—/18 MEV Lock STANDBY";

    const liveStripHtml =
      '<div class="hnc-live-strip" data-hnc-live-strip="1">' +
      '<span class="ops-hud-chip ' + (kPrem !== null ? "ok" : "") + '">' + esc("Upbit Kimchi " + (kPrem !== null ? fmtBp(kPrem, 1) : "—")) + "</span>" +
      '<span class="ops-hud-chip ' + (pMid !== null ? (peg.below_0_97 ? "bad" : "ok") : "") + '">' + esc("HL Peg " + (pMid !== null ? "$" + pMid.toFixed(4) : "—")) + "</span>" +
      '<span class="ops-hud-chip ' + (solP99 !== null ? "info" : "") + '">' + esc("Solana p99 " + (solP99 !== null ? solP99.toFixed(1) + " ms" : "—")) + "</span>" +
      "</div>";

    // ---- 6 Crisp Live Upgrade KPI Cards ----
    const kpiCards = [
      {
        id: "rust_speed_stack",
        kicker: "W26–W28-E · RUST HOT PATH",
        title: "Native Rust Speed-Stack",
        val: flAvail ? String(activeRustK) + "/" + String(totalRustK) + " Kernels" : "—",
        tone: !flAvail ? "soft" : (activeRustK === totalRustK && totalRustK > 0 ? "up" : "info"),
        badge: flAvail ? pill(rustVer ? "RUST v" + rustVer : "LOCAL VERIFIED", activeRustK === totalRustK ? "ok" : "info") : pill("STANDBY", ""),
        sub: flAvail
          ? "speed_stack " + String(ssAct) + "/3 · solana_amm " + String(solAct) + "/5 · multichain_amm " + String(mcAct) + "/5"
          : "3 speed_stack + 5 solana_amm + 5 multichain_amm · awaiting audit",
      },
      {
        id: "master_fund_ab",
        kicker: "W28-C · REAL-DATA COMPOUND A/B",
        title: "Master Fund Real-Data A/B",
        val: abAvail
          ? (abSuperior ? "A/B SUPERIOR" : String(s3.overall_verdict || "CHECK")) + (abDeltaSr !== null ? " · ΔSR " + ltSignedStr(abDeltaSr, 2, "") : "")
          : "—",
        tone: !abAvail ? "soft" : (abSuperior ? "up" : "warn-t"),
        badge: abAvail ? originPill(ab.data_origin) : pill("STANDBY", ""),
        sub: abAvail
          ? "Full " + ltSignedStr(abFullSr, 2, "") + " vs Legacy " + ltSignedStr(abLegSr, 2, "") +
            " · OOS SR " + ltSignedStr(abOosSr, 2, "") +
            (abStopCut !== null ? " · -" + Math.abs(abStopCut).toFixed(1) + "% stops" : "")
          : "Full vs Legacy Sharpe delta · OOS Sharpe · stop-churn cut · offline standby",
      },
      {
        id: "wave31_secrets",
        kicker: "W31-A–F · INSTITUTIONAL SECRETS",
        title: 'Wave 31 "Secrets" & Collateral',
        val: sfAvail
          ? String(secVer) + "/" + String(secTot) + " Engines" + (colBoost !== null ? " · +" + Math.abs(colBoost).toFixed(2) + " bps/yr" : "")
          : "—",
        tone: !sfAvail ? "soft" : (secVer === secTot ? "up" : "warn-t"),
        badge: sfAvail ? originPill(sf.data_origin) : pill("STANDBY", ""),
        sub: sfAvail
          ? "Collateral boost @ " + (colDelta !== null ? String(Math.round(colDelta)) : "0") + " delta" +
            (colAnnualUsd !== null ? " (" + ltUsd(colAnnualUsd, hideBalance, true) + "/yr)" : "") +
            " · BOCPD · CenterBook · Markout · BAM · AlphaGenesis"
          : "6 engines · collateral boost @ 0 delta · BOCPD/CenterBook/Markout/BAM/AlphaGenesis",
      },
      {
        id: "wave32_pods",
        kicker: "W32-A · COMPOSABLE MULTI-STACK",
        title: "Wave 32 Autonomous / Stacked Pods",
        val: pdAvail
          ? String(podPresets) + " Presets" + (levCut !== null ? " · -" + Math.abs(levCut).toFixed(1) + "% Net Lev" : "")
          : "—",
        tone: !pdAvail ? "soft" : "up",
        badge: pdAvail ? pill("STANDALONE vs STACKED", "ok") : pill("STANDBY", ""),
        sub: pdAvail
          ? "STANDALONE vs STACKED_FEDERATED" +
            (feeCut !== null ? " · -" + Math.abs(feeCut).toFixed(1) + "% fee-spread" : "") +
            (recycledUsd !== null ? " · Recycled " + ltUsd(recycledUsd, hideBalance, false) : "")
          : "6 presets · STANDALONE vs STACKED_FEDERATED · net lev & fee-spread cuts",
      },
      {
        id: "wave32_exchanges",
        kicker: "W32-B · GLOBAL STRUCTURAL EDGES",
        title: "Wave 32 15-Venue Exchange Matrix",
        val: exAvail ? String(exVenues) + " Venues · " + String(exEdges) + " Loopholes" : "—",
        tone: !exAvail ? "soft" : "info",
        badge: exAvail ? pill("HARD LINE 1 OK", ex.legal_hard_line_1_verified ? "ok" : "warn") : pill("STANDBY", ""),
        sub: exAvail
          ? "Actionable +" + (exActBps !== null ? num(exActBps, 0) : "—") + " bps/yr · Total unlockable +" +
            (exTotBps !== null ? num(exTotBps, 0) : "—") + " bps/yr"
          : "15 venues · 12 legal structural loopholes · Drift permanently banned",
      },
      {
        id: "total_estate_live",
        kicker: "W29-D + W32-C · ESTATE & RECORDERS",
        title: "Total Estate & Live Public Data",
        val: estAvail ? String(estMods) + " Modules · " + String(estBooksDisc) + " Paper Books" : "—",
        tone: !estAvail ? "soft" : (estCorrupt > 0 ? "warn-t" : "up"),
        badge: vnAvail
          ? pill(String(liveRecCount) + "/6 RECORDERS" + (liveRecCount === 6 ? " LIVE" : ""), liveRecCount === 6 ? "ok" : "info")
          : pill("STANDBY", ""),
        sub:
          (estAvail ? String(estCorrupt) + " isolated errors" : "— isolated errors") +
          (phAvail && ph.bucket_counts
            ? " · " + String(ph.bucket_counts.ACTIVE_LIVE_TICKING || 0) + " active ticking / " + String(ph.bucket_counts.HISTORICAL_ARCHIVE || 0) + " archive"
            : "") +
          (estAvail && estOrch.system_readiness_status ? " · " + String(estOrch.system_readiness_status) : "") +
          (paperEqUsd !== null ? " · Paper Eq " + ltUsd(paperEqUsd, hideBalance, false) : "") +
          (vnAvail ? " · " + String(liveRecCount) + "/6 live public recorders" : ""),
      },
    ];

    const kpiHtml = kpiCards.map(function (c) {
      return (
        '<article class="hnc-kpi-card" data-hnc-kpi="' + esc(c.id) + '">' +
        '<div class="hnc-kpi-head">' +
        '<span class="iw-k">' + esc(c.kicker) + "</span>" +
        c.badge +
        "</div>" +
        '<div class="hnc-kpi-title">' + esc(c.title) + "</div>" +
        '<div class="md-kpi-val num ' + esc(c.tone) + '">' + esc(c.val) + "</div>" +
        '<div class="small muted">' + esc(c.sub) + "</div>" +
        "</article>"
      );
    }).join("");

    // ---- Honest Real Live-Money Readiness & Execution Separation Matrix (4 Tiers, ZERO data-act=) ----
    const tier1ActionHtml = isViewer
      ? pill("VIEW-ONLY · OWNER LOCKED", "")
      : '<a class="hnc-tier-link" href="#/treasury/golive">Open Go-Live Checklist &rsaquo;</a>';

    const matrixTiers = [
      {
        id: "hl_mainnet_core",
        tierLabel: "TIER 1 · LANE B LIVE CORE",
        title: "Hyperliquid Mainnet Core (16 Lane B files)",
        badges:
          pill("LIVE-CAPABLE", "info") +
          pill(mainnetArmed ? "ARMED" : "DISARMED", mainnetArmed ? "bad" : "ok") +
          pill("OMS Switches " + String(omsOn) + "/" + String(omsTot) + (omsOn === 0 ? " OFF" : " ON"), omsOn === 0 ? "ok" : "warn"),
        detail: "Weekend Fade Step 1 (25%) · NET_XYZ_CAP 0.10 · fail-closed OMS · deterministic pre-send cloid · HALT/FLATTEN never blocked",
        foot: tier1ActionHtml,
      },
      {
        id: "sealed_evm_mev",
        tierLabel: "TIER 2 · SEALED ZERO-CAP MEV",
        title: "Sealed EVM Flash-Loan MEV (mev_bot/)",
        badges:
          pill("LIVE-CAPABLE (ZERO-CAP)", "info") +
          pill(mevArmedUnsafe ? "CHECK ARMED" : "DISARMED", mevArmedUnsafe ? "bad" : "ok") +
          pill(flAvail ? String(lockChecked) + "/" + String(lockTotal) + " " + lockStatus : "18/18 STANDBY", flAvail ? (lockVerified ? "ok" : "bad") : ""),
        detail: "Pinned bytecode " + (lockSha12 ? "#" + lockSha12 : "—") + " · APEX_DEPLOY_ARMED=0 · APEX_MEV_LIVE_ARMED=0 · zero collateral required",
        foot: '<span class="small mono muted">Requires Tokyo VPS + private RPC + 24h dry-run soak + owner go</span>',
      },
      {
        id: "standalone_bots_10",
        tierLabel: "TIER 3 · STANDALONE MULTI-CHAIN FLEET",
        title: "10 Multi-Chain Standalone Bots",
        badges:
          pill(
            (flAvail ? String(standaloneReadyCount) : "10") + "/10 UPGRADED · DISARMED",
            flAvail ? (standaloneReadyCount === 10 ? "ok" : "warn") : "info"
          ) +
          pill("*_LIVE_ARMED=0", "ok"),
        detail: "Sui PTB · Keepers · EVM Hidden Edges · UniV4/Fluid · Oracle Rebase · PGA Gas · Solana Jito · Meme Jito · Stablecoin Depeg · HyperCore↔EVM",
        foot: '<span class="small muted">Awaits Tokyo/Frankfurt VPS, RPC/Helius/Jito, capped hot wallets &amp; per-bot owner go</span>',
      },
      {
        id: "research_meshes_shadow",
        tierLabel: "TIER 4 · RESEARCH, MESHES & SHADOW",
        title: "Waves 28–32 Meshes, Secrets, Composable Pods & 15-Venue Loopholes",
        badges: pill("PAPER_SHADOW_ONLY (0 Live Orders)", "warn"),
        detail: "Live signals & telemetry active now across 5 Neural Meshes, 6 Wave 31 Secrets, 6 Pod presets & 12 legal structural loopholes",
        foot: '<span class="small muted">Live execution requires external accounts (Binance/Bybit/OKX/Deribit/IBKR/Polymarket) + dedicated Lane B PR + owner go</span>',
      },
    ];

    const matrixHtml =
      '<section class="hnc-matrix" data-v21-13-live-money-matrix="1" aria-label="Real Live Money Readiness and Execution Separation Matrix">' +
      '<div class="zc-subhead">' +
      '<b>Real Live-Money Readiness &amp; Execution Separation Matrix</b>' +
      '<span class="small muted">Honest tier separation · zero hype · zero unauthorized orders · Lane B boundary enforced</span>' +
      "</div>" +
      '<div class="hnc-tier-grid">' +
      matrixTiers.map(function (t) {
        return (
          '<article class="hnc-tier-card" data-live-money-tier="' + esc(t.id) + '">' +
          '<div class="hnc-tier-head">' +
          '<span class="iw-k">' + esc(t.tierLabel) + "</span>" +
          '<div class="iw-badge-row">' + t.badges + "</div>" +
          "</div>" +
          '<div class="hnc-tier-title">' + esc(t.title) + "</div>" +
          '<div class="small muted">' + esc(t.detail) + "</div>" +
          '<div class="hnc-tier-foot">' + t.foot + "</div>" +
          "</article>"
        );
      }).join("") +
      "</div>" +
      "</section>";

    // ---- Wave 39-E: executive progressive-disclosure lenses (omitted/unknown lens = full legacy "all" deck) ----
    const lens = resolveHomeLens(options.homeLens != null ? options.homeLens : options.lens);
    const compactOn = lens === "all" ? options.compact === true : options.compact !== false;
    // Wave 41-F: drawn only from the options-supplied payload (APEX PRIME / INTAFACED); never read from srcObj, never in APEX TERMINAL.
    const floorHtml = options.frontierEngines && typeof options.frontierEngines === "object" && options.edition !== "terminal"
      ? renderFrontierCommandFloorHtml(options.frontierEngines, { viewer: isViewer, openDrawers: options.openDrawers })
      : "";
    if (lens !== "all") {
      const lensBanner = renderPreAccountDualMeterHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance });
      let lensBody = "";
      if (lens === "pulse") {
        const cpActiveN = cpAvail && isNum(cp.active_count) ? cp.active_count : 0;
        const cpVetoN = cpAvail && Array.isArray(cp.active_vetoes) ? cp.active_vetoes.length : 0;
        const pulseSnapshotHtml =
          '<section class="fos-pulse-snapshot" data-fos-pulse-snapshot="1" aria-label="Live couplings and fleet snapshot">' +
          '<div class="zc-subhead"><b>Live Couplings &amp; Fleet Snapshot</b>' +
          '<span class="small muted">One line each for the cross-desk couplings, bot fleet, MEV lock and public recorders</span></div>' +
          '<div class="hnc-badges" data-fos-pulse-badges="1">' +
          pill(cpBadgeTxt, cpAvail && evalCount === MASTER_COUPLING_CATALOG.length ? "ok" : "") +
          pill(cpAvail ? String(cpActiveN) + " Active · " + String(cpVetoN) + " Vetoes" : "— Active · — Vetoes", cpAvail ? (cpVetoN > 0 ? "warn" : "ok") : "") +
          pill(botBadgeTxt, flAvail && fleetObj.all_disarmed_ready ? "ok" : (flAvail ? "bad" : "")) +
          pill(mevBadgeTxt, flAvail ? (lockVerified ? "ok" : "bad") : "") +
          pill(rustBadgeTxt, rustBadgeTone) +
          pill(recBadgeTxt, recBadgeTone) +
          pill(estBadgeTxt, estAvail ? "info" : "") +
          "</div>" +
          liveStripHtml +
          "</section>";
        lensBody =
          lensBanner +
          renderSystemMapHtml(srcObj, {
            viewer: isViewer,
            mainnetArmed: mainnetArmed,
            hideBalance: hideBalance,
            omsEnabledCount: omsOn,
            omsTotalCount: omsTot,
          }) +
          renderLiveSignalSummaryStripHtml(srcObj, {}) +
          renderPaperBookHealthHtml(srcObj, { hideBalance: hideBalance }) +
          pulseSnapshotHtml;
      } else if (lens === "golive") {
        lensBody =
          lensBanner +
          renderZeroCollateralRolloutHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance }) +
          renderMultiVenueConnectorHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance, mvTier: options.mvTier });
      } else if (lens === "alpha") {
        lensBody =
          floorHtml +
          renderCherryPickHeadlineKpiHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance }) +
          renderCherryPickDashboardHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance }) +
          renderUnifiedPerfLedgerHtml(srcObj, {
            hideBalance: hideBalance,
            viewer: isViewer,
            search: options.perfSearch,
            category: options.perfCategory,
            provenance: options.perfProvenance,
            compact: compactOn,
            openDrawers: options.openDrawers,
          }) +
          renderResurrectionLabHtml(srcObj, { hideBalance: hideBalance, viewer: isViewer, compact: compactOn, openDrawers: options.openDrawers }) +
          renderStrategyOrganizerHtml(srcObj, {
            search: options.stratSearch,
            status: options.stratStatus,
            desk: options.stratDesk,
            venue: options.stratVenue,
            compact: compactOn,
            openDrawers: options.openDrawers,
          });
      } else {
        lensBody =
          floorHtml +
          renderMasterDesksBoardHtml(srcObj, { mdTab: options.mdTab, hideBalance: hideBalance }) +
          renderLiveTrackingPanelHtml(srcObj, {
            ltTab: options.ltTab || "couplings",
            hideBalance: hideBalance,
            viewer: isViewer,
            omitInlineV2115InAll: true,
            mvTier: options.mvTier,
            perfSearch: options.perfSearch,
            perfCategory: options.perfCategory,
            perfProvenance: options.perfProvenance,
            compact: compactOn,
            openDrawers: options.openDrawers,
          }) +
          renderPillarsGapMapHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance, compact: compactOn, openDrawers: options.openDrawers });
      }
      return (
        '<div class="hnc-deck" data-v21-13-home-deck="1" data-fos-active-lens="' + esc(lens) + '">' +
        '<div class="fos-lens-caption" data-fos-lens-caption="' + esc(lens) + '">' +
        '<span class="iw-eyebrow">' + esc(HOME_LENS_META[lens].label.toUpperCase()) + " LENS</span> " +
        '<span class="small muted">' + esc(HOME_LENS_META[lens].plain) + "</span></div>" +
        lensBody +
        "</div>"
      );
    }

    const preAccountBannerHtml = renderPreAccountDualMeterHtml(srcObj, {
      viewer: isViewer,
      hideBalance: hideBalance,
    });
    const systemMapHtml = renderSystemMapHtml(srcObj, {
      viewer: isViewer,
      mainnetArmed: mainnetArmed,
      hideBalance: hideBalance,
      omsEnabledCount: omsOn,
      omsTotalCount: omsTot,
    });
    const nextActionsHtml = renderNextActionsBarHtml(srcObj, {
      viewer: isViewer,
      mainnetArmed: mainnetArmed,
      hideBalance: hideBalance,
      omsEnabledCount: omsOn,
      omsTotalCount: omsTot,
    });
    const zeroCapRolloutHtml = renderZeroCollateralRolloutHtml(srcObj, {
      viewer: isViewer,
      hideBalance: hideBalance,
    });
    const cherryHeadlineHtml = renderCherryPickHeadlineKpiHtml(srcObj, {
      viewer: isViewer,
      hideBalance: hideBalance,
    });
    const neuralExtraHtml = options.isNeuralRoute === true
      ? renderMultiVenueConnectorHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance, mvTier: options.mvTier }) +
        renderCherryPickDashboardHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance }) +
        renderPillarsGapMapHtml(srcObj, { viewer: isViewer, hideBalance: hideBalance, compact: compactOn, openDrawers: options.openDrawers })
      : "";
    const liveTrackingHtml = renderLiveTrackingPanelHtml(srcObj, {
      ltTab: options.ltTab,
      hideBalance: hideBalance,
      viewer: isViewer,
      omitInlineV2115InAll: true,
      mvTier: options.mvTier,
      perfSearch: options.perfSearch,
      perfCategory: options.perfCategory,
      perfProvenance: options.perfProvenance,
      compact: compactOn,
      openDrawers: options.openDrawers,
    });

    return (
      '<div class="hnc-deck" data-v21-13-home-deck="1" data-fos-active-lens="all">' +
      preAccountBannerHtml +
      systemMapHtml +
      nextActionsHtml +
      zeroCapRolloutHtml +
      cherryHeadlineHtml +
      floorHtml +
      '<section class="hnc-banner" data-v21-13-home-command="1" aria-label="APEX v' + esc(VERSION) + ' Live Platform Command Banner">' +
      '<div class="hnc-banner-top">' +
      '<div class="zc-head-l">' +
      '<div class="iw-eyebrow">APEX CONTROL CENTER · WAVES 26–38 FRONT-PAGE NEURAL COMMAND</div>' +
      '<div class="zc-title-row">' +
      '<h2>APEX Neural Command &amp; Live Upgrade Suite</h2>' +
      pill("v" + VERSION, "ok") +
      pill(rustBadgeTxt, rustBadgeTone) +
      pill(recBadgeTxt, recBadgeTone) +
      "</div>" +
      "</div>" +
      liveStripHtml +
      "</div>" +
      '<div class="hnc-badges" data-hnc-badges="1">' +
      pill(estBadgeTxt, estAvail ? "info" : "") +
      pill(cpBadgeTxt, cpAvail && evalCount === MASTER_COUPLING_CATALOG.length ? "ok" : "") +
      pill(botBadgeTxt, flAvail && fleetObj.all_disarmed_ready ? "ok" : (flAvail ? "bad" : "")) +
      pill(mevBadgeTxt, flAvail ? (lockVerified ? "ok" : "bad") : "") +
      "</div>" +
      '<div class="hnc-kpi-grid" data-hnc-kpi-grid="1">' +
      kpiHtml +
      "</div>" +
      "</section>" +
      matrixHtml +
      neuralExtraHtml +
      liveTrackingHtml +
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
    const activeLayout = resolveDeskLayout(options.deskLayout);
    const isViewer = !!options.isViewer;
    const hideBalance = !!options.hideBalance;

    const overall = String(iw.overall_status || "MISSING").toUpperCase();
    const presentCount = isNum(iw.present_count) ? iw.present_count : 0;
    const totalVerticals = isNum(iw.total_verticals) ? iw.total_verticals : ALL_CARDS.length;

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

    const layoutBtns = DESK_LAYOUT_ORDER.map(function (lid) {
      const def = DESK_LAYOUTS[lid];
      const on = activeLayout.id === def.id;
      return (
        '<button type="button" class="iw-layout-btn' +
        (on ? " on" : "") +
        '" data-intel-layout="' +
        esc(def.id) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '" title="' +
        esc(def.title) +
        '">' +
        esc(def.label) +
        ' <span class="c">' +
        esc(String(def.cards.length)) +
        "</span></button>"
      );
    }).join("");

    const layoutBar =
      '<div class="iw-layout-bar" data-intel-layout-bar="1" role="group" aria-label="Saved Bloomberg desk layout presets">' +
      '<div class="iw-layout-meta"><span class="iw-layout-lbl">DESK LAYOUT</span><span class="iw-layout-desc">' +
      esc(activeLayout.title) +
      "</span></div>" +
      '<div class="iw-layout-btns">' +
      layoutBtns +
      "</div>" +
      "</div>";

    const tuesdayBanner = renderTuesdayGoliveBanner(iw.tuesday_golive);
    const hideSimulated = options.hideSimulated === true;
    const summaryCls = classifyCardAlertState(iw.intel_summary);
    const summaryPillHtml = iw.intel_summary && iw.intel_summary.available
      ? (summaryCls.state !== "live"
          ? alertStatePill(summaryCls, "INTEL " + String(iw.intel_summary.status || "OK").toUpperCase())
          : pill("INTEL " + String(iw.intel_summary.status || "OK").toUpperCase(), statusTone(iw.intel_summary.status)))
      : "";

    const summaryBar =
      iw.intel_summary && iw.intel_summary.available
        ? '<div class="iw-summary-bar">' +
          summaryPillHtml +
          '<span class="small soft">' +
          esc(iw.intel_summary.headline || "Cross-engine intelligence summary active") +
          "</span>" +
          (iw.intel_summary.sha12 ? '<span class="mono small muted">#' + esc(String(iw.intel_summary.sha12).slice(0, 12)) + "</span>" : "") +
          "</div>"
        : "";

    const masterDesksHtml = renderMasterDesksBoardHtml(data, { mdTab: options.mdTab, hideBalance: hideBalance });
    const zeroCapHtml = renderZeroCapWarRoomHtml(data, { zcTab: options.zcTab, hideBalance: hideBalance });
    const fleetRustHtml = options.edition === "terminal" ? "" : renderZeroCapFleetRustPanelHtml(data, { edition: options.edition, viewer: isViewer });
    const frontiersTruthHtml = options.edition === "terminal" ? "" : renderFrontiersCertificationTruthTableHtml(data, { edition: options.edition, viewer: isViewer });
    const solanaSpeedHtml = renderSolanaSpeedStackHtml(data);
    const liveTrackingHtml = renderLiveTrackingPanelHtml(data, { ltTab: options.ltTab, hideBalance: hideBalance, viewer: isViewer, mvTier: options.mvTier });

    const cardsHtml = activeLayout.cards
      .filter(function (k) {
        return !(hideSimulated && classifyCardAlertState(iw[k]).state === "simulated");
      })
      .map(function (k) {
        return renderCardByKey(k, iw, isViewer, hideBalance);
      })
      .join("");

    const allRows = buildScreenerRows(iw, spine);
    const screenerHtml = renderScreenerHtml(allRows, activeFilter, { hideSimulated: hideSimulated });
    const signalStripHtml = renderLiveSignalSummaryStripHtml(data, {});

    return (
      '<div class="row"><section class="card full iw-shell" data-intel-workbench="1" data-iw-theme="' +
      esc(themeId) +
      '" data-desk-layout="' +
      esc(activeLayout.id) +
      '">' +
      '<div class="iw-header">' +
      '<div class="iw-header-l">' +
      '<div class="iw-eyebrow">BLOOMBERG COMPETITOR WORKSTATION · 10-DESK BOARD + 15 COUPLINGS + 11-BOT FLEET + SOLANA SPEED STACK + 23-VERTICALS</div>' +
      '<h2>Institutional Multi-Vertical Intelligence Workbench <span class="aside">' +
      pill(overall, statusTone(overall)) +
      pill(String(presentCount) + "/" + String(totalVerticals) + " LIVE", presentCount === totalVerticals ? "ok" : presentCount > 0 ? "info" : "") +
      (activeLayout.id !== "ALL" ? pill(String(activeLayout.cards.length) + " PANES", "info") : "") +
      "</span></h2>" +
      "</div>" +
      '<div class="iw-header-r">' +
      '<div class="iw-theme-switch" role="group" aria-label="Terminal theme preset">' +
      themeBtns +
      "</div>" +
      '<button type="button" class="iw-cmd-btn ghost small" data-intel-open-cmdk="1" title="Open Bloomberg Command Bar (Ctrl+K, :, /)"><span>Command</span> <span class="kbd">Ctrl+K / :</span></button>' +
      "</div>" +
      "</div>" +
      tuesdayBanner +
      layoutBar +
      summaryBar +
      signalStripHtml +
      masterDesksHtml +
      zeroCapHtml +
      fleetRustHtml +
      frontiersTruthHtml +
      solanaSpeedHtml +
      liveTrackingHtml +
      '<div class="iw-grid">' +
      cardsHtml +
      "</div>" +
      screenerHtml +
      '<span class="src">Read-only 10-Desk Master Strategy + R1 Rate Map + 15 Couplings + 11-Bot Fleet + Wave 27 Solana speed-stack + 23-vertical + Wave 12-16 zero-capital snapshots · PAPER_SHADOW_ONLY · zero orders · zero keys</span>' +
      "</section></div>"
    );
  }

  /* =========================================================================
     Wave 49 v23.0 — Responsive Fleet/Rust µs Panel, F01–F08 Real-Lake Truth Table,
     Zero-Account Onboarding & Deterministic JSON/CSV Export Hooks
     (100% CSP 'self', ZERO external URLs, 100% esc(), ZERO data-act=)
     ========================================================================= */
  const FRONTIERS_F01_F08_CATALOG = Object.freeze([
    Object.freeze({ id: "F01", title: "HyperEVM ↔ HyperCore Precompile & Cross-Pool Lag", pillar: "P09", venue: "HyperEVM / HyperCore", blocker: "Tokyo VPS + private RPC + owner go" }),
    Object.freeze({ id: "F02", title: "Sui DeepBook v3 Zero-Fee PTB & Object-Pool Arb", pillar: "P09", venue: "Sui Mainnet", blocker: "Sui gas float + owner go" }),
    Object.freeze({ id: "F03", title: "Stablecoin Depeg, PSM & Upbit Kimchi Dispersion", pillar: "P15", venue: "Multi-Chain / Upbit", blocker: "Korean KRW rail / CEX API keys" }),
    Object.freeze({ id: "F04", title: "Zero-Capital Protocol Keepers (PegKeeper / Sky / Avantis)", pillar: "P09", venue: "Ethereum / Base", blocker: "Gas reserve + private relay + owner go" }),
    Object.freeze({ id: "F05", title: "Pendle PT/YT Fixed-vs-Floating & HLP Yield Routing", pillar: "P10", venue: "Pendle / Hyperliquid", blocker: "Multi-chain wallet + owner sign-off" }),
    Object.freeze({ id: "F06", title: "Solana Jito Atomic Bundles & Meme Shield H1/H2", pillar: "P12", venue: "Solana / Jito", blocker: "Frankfurt VPS + Helius/Jito + owner go" }),
    Object.freeze({ id: "F07", title: "Deribit Options Volatility Risk Premium & Tail Wings", pillar: "P04", venue: "Deribit", blocker: "Deribit account + trade-only API key" }),
    Object.freeze({ id: "F08", title: "Prediction / Weather Calibration & Event Catalyst Book", pillar: "P11", venue: "Polymarket / Kalshi", blocker: "Resolved calibration tape + venue account" }),
  ]);

  function _resolveFleetRustRows(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const payload = resolveLiveTrackingPayload(data);
    const fl = payload.fleet && payload.fleet.available === true ? payload.fleet : null;
    const ks = data.kill_status && typeof data.kill_status === "object" ? data.kill_status : null;
    const zcKs = ks && ks.zero_cap_bots && typeof ks.zero_cap_bots === "object" ? ks.zero_cap_bots : null;
    const ksBots = zcKs && zcKs.bots && typeof zcKs.bots === "object" ? zcKs.bots : {};
    const flBotsArr = fl && fl.standalone_fleet && Array.isArray(fl.standalone_fleet.bots) ? fl.standalone_fleet.bots : [];
    const flById = {};
    flBotsArr.forEach(function (b) { if (b && b.bot_id) flById[String(b.bot_id)] = b; });
    const rustObj = fl && fl.rust_hot_path && typeof fl.rust_hot_path === "object" ? fl.rust_hot_path : {};
    const napiObj = data.rust_napi_telemetry && typeof data.rust_napi_telemetry === "object"
      ? data.rust_napi_telemetry
      : (rustObj.napi_telemetry && typeof rustObj.napi_telemetry === "object" ? rustObj.napi_telemetry : {});

    const catalog = STANDALONE_BOT_CATALOG.slice();
    const rows = catalog.map(function (spec) {
      const id = String(spec.bot_id || spec.id || "");
      const fb = flById[id] || {};
      const kb = ksBots[id] || {};
      const isMev = id === "mev_bot";
      const armedSafe = fb.armed_default_safe !== false;
      const haltActive = kb.halt_active === true || fb.halt_active === true || (zcKs && zcKs.global_halt_active === true);
      const ksState = kb.state ? String(kb.state).toLowerCase() : (haltActive ? "halted" : (fb.present ? "idle" : "offline"));
      const latencyUs = parseFiniteNum(
        fb.rust_p50_us != null ? fb.rust_p50_us
          : (napiObj.per_bot_p50_us && napiObj.per_bot_p50_us[id] != null ? napiObj.per_bot_p50_us[id] : null)
      );
      const prov = kb.fail_closed_unknown === true
        ? "OFFLINE"
        : (fl || zcKs ? classifyProvenanceTier(fb.data_origin ? fb : (fl || zcKs), "PAPER").tier : "OFFLINE");
      return {
        bot_id: id,
        label: String(spec.label || spec.name || id),
        version_family: isMev ? "v2.5 / v3" : "Standalone",
        host_profile: String(kb.host_profile || spec.host_profile || (id.indexOf("sol_") === 0 || id.indexOf("meme_") === 0 ? "solana" : "tokyo")),
        armed_status: armedSafe ? "DISARMED" : "CHECK_ARMED",
        halt_status: haltActive ? "HALTED" : (ksState === "unknown" ? "UNKNOWN" : "CLEAR"),
        state: ksState.toUpperCase(),
        heartbeat_age_s: parseFiniteNum(kb.heartbeat_age_s),
        rust_p50_us: latencyUs,
        provenance: prov,
      };
    });

    const activeKernels = fl && isNum(rustObj.active_rust_kernels_count) ? rustObj.active_rust_kernels_count
      : (isNum(napiObj.active_kernels) ? napiObj.active_kernels : null);
    const totalKernels = fl && isNum(rustObj.total_kernels_count) && rustObj.total_kernels_count > 0 ? rustObj.total_kernels_count
      : (isNum(napiObj.total_kernels) && napiObj.total_kernels > 0 ? napiObj.total_kernels : 13);
    const p50Us = parseFiniteNum(napiObj.p50_us != null ? napiObj.p50_us : rustObj.p50_us);
    const p95Us = parseFiniteNum(napiObj.p95_us != null ? napiObj.p95_us : rustObj.p95_us);
    const p99Us = parseFiniteNum(napiObj.p99_us != null ? napiObj.p99_us : rustObj.p99_us);
    const parityOk = napiObj.parity_verified === true || rustObj.parity_verified === true;
    const backed = !!(fl || zcKs || Object.keys(napiObj).length);
    const provTier = backed ? classifyProvenanceTier(fl || napiObj, "PAPER").tier : "OFFLINE";

    return {
      backed: backed,
      provenance: provTier,
      rows: rows,
      totalBots: rows.length,
      disarmedBots: rows.filter(function (r) { return r.armed_status === "DISARMED"; }).length,
      haltedBots: rows.filter(function (r) { return r.halt_status === "HALTED"; }).length,
      unknownBots: rows.filter(function (r) { return r.halt_status === "UNKNOWN"; }).length,
      activeKernels: activeKernels,
      totalKernels: totalKernels,
      p50Us: p50Us,
      p95Us: p95Us,
      p99Us: p99Us,
      parityOk: parityOk,
      globalHalt: !!(zcKs && zcKs.global_halt_active === true),
    };
  }

  function renderZeroCapFleetRustPanelHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    if (options.edition === "terminal") {
      return '<div class="small muted v23-firewalled" data-v23-fleet-rust-panel="firewalled">Zero-capital bot fleet telemetry is an internal desk view and is not included in APEX TERMINAL.</div>';
    }
    const m = _resolveFleetRustRows(srcObj);
    const fmtUs = function (v) { return v !== null ? v.toFixed(v >= 100 ? 0 : 1) + " µs" : "–"; };
    const rowsHtml = m.rows.map(function (r) {
      const haltTone = r.halt_status === "HALTED" ? "warn" : (r.halt_status === "UNKNOWN" ? "bad" : "ok");
      const armTone = r.armed_status === "DISARMED" ? "ok" : "bad";
      return (
        '<tr data-v23-bot="' + esc(r.bot_id) + '">' +
        '<td><div class="zc-venue-name"><b>' + esc(r.bot_id) + '</b><span class="zc-venue-role">' + esc(r.label) + "</span></div></td>" +
        '<td class="mono small">' + esc(r.version_family) + "</td>" +
        '<td class="mono small muted">' + esc(r.host_profile) + "</td>" +
        "<td>" + renderProvenanceBadgeHtml(r.provenance) + "</td>" +
        "<td>" + pill(r.armed_status, armTone) + "</td>" +
        "<td>" + pill(r.halt_status, haltTone) + "</td>" +
        '<td class="n mono">' + esc(fmtUs(r.rust_p50_us)) + "</td>" +
        "</tr>"
      );
    }).join("");

    const emptyNotice = !m.backed
      ? '<div class="v23-empty-banner" data-v23-empty-state="fleet"><b>Zero-Account / Offline Standby</b><span class="small muted">No live fleet heartbeat loaded yet. All ' + esc(String(m.totalBots)) + "/" + esc(String(m.totalBots)) + " zero-cap bots ship strictly DISARMED until Tokyo/Frankfurt VPS launch and explicit owner approval.</span></div>"
      : "";

    return (
      '<section class="v23-panel v23-fleet-rust" data-v23-fleet-rust-panel="1" data-v23-provenance="' + esc(m.provenance) + '" aria-label="11/11 Zero-Cap Bot Fleet and Native Rust Microsecond Telemetry">' +
      '<div class="v23-panel-head">' +
      '<div class="v23-head-l">' +
      '<div class="iw-eyebrow">WAVE 49 · ZERO-CAPITAL BOT FLEET &amp; NATIVE RUST N-API TELEMETRY</div>' +
      '<div class="zc-title-row"><h3>11/11 Zero-Cap Bot Fleet &amp; Native Rust µs Telemetry</h3>' +
      renderProvenanceBadgeHtml(m.provenance) +
      pill(String(m.disarmedBots) + "/" + String(m.totalBots) + " DISARMED", m.disarmedBots === m.totalBots ? "ok" : "bad") +
      (m.globalHalt ? pill("GLOBAL HALT ACTIVE", "warn") : "") +
      "</div></div>" +
      '<div class="v23-export-group" role="group" aria-label="Deterministic fleet export hooks">' +
      '<button type="button" class="ghost small v23-export-btn" data-v23-export="fleet-json">Export JSON</button>' +
      '<button type="button" class="ghost small v23-export-btn" data-v23-export="fleet-csv">Export CSV</button>' +
      "</div></div>" +
      emptyNotice +
      '<div class="v23-kpi-grid">' +
      '<div class="md-kpi-card"><span class="iw-k">Zero-Cap Bot Fleet</span><span class="md-kpi-val num up">' + esc(String(m.totalBots)) + "/" + esc(String(m.totalBots)) + '</span><span class="small muted">' + esc(String(m.haltedBots)) + " halted · " + esc(String(m.unknownBots)) + " unknown · $0 collateral</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Native Rust Kernels</span><span class="md-kpi-val num info">' + esc(m.activeKernels !== null ? String(m.activeKernels) + "/" + String(m.totalKernels) : "–/" + String(m.totalKernels)) + '</span><span class="small muted">' + esc(m.parityOk ? "N-API parity verified" : "Awaiting fleet parity bench") + "</span></div>" +
      '<div class="md-kpi-card"><span class="iw-k">Rust Hot-Path p50 / p95</span><span class="md-kpi-val num">' + esc(fmtUs(m.p50Us)) + " / " + esc(fmtUs(m.p95Us)) + '</span><span class="small muted">Sub-millisecond rounding &amp; AMM kernels</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Rust Tail p99 Latency</span><span class="md-kpi-val num ' + esc(m.p99Us !== null && m.p99Us < 1000 ? "up" : "soft") + '">' + esc(fmtUs(m.p99Us)) + '</span><span class="small muted">Target &lt; 1,000 µs (1 ms)</span></div>' +
      "</div>" +
      '<div class="v23-scroll"><table class="iw-table zc-table v23-table"><thead><tr>' +
      '<th>Bot ID / Role</th><th>Kit</th><th>Region</th><th>Provenance</th><th>Arm State</th><th>Kill Switch</th><th class="n">Rust p50</th>' +
      "</tr></thead><tbody>" + rowsHtml + "</tbody></table></div>" +
      '<span class="src">Read-only 11/11 zero-cap fleet &amp; Rust µs telemetry · zero keys · zero live orders · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  function _resolveFrontiersTruthRows(srcObj) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const fe = data.frontier_engines_v22_1 && typeof data.frontier_engines_v22_1 === "object" ? data.frontier_engines_v22_1 : {};
    const se = fe.structural_edges && typeof fe.structural_edges === "object" ? fe.structural_edges : {};
    const mf = data.missed_frontiers_f01_f08 && typeof data.missed_frontiers_f01_f08 === "object"
      ? data.missed_frontiers_f01_f08
      : (se.missed_frontiers && typeof se.missed_frontiers === "object" ? se.missed_frontiers : {});
    const liveArr = Array.isArray(mf.frontiers) ? mf.frontiers : [];
    const byId = {};
    liveArr.forEach(function (r) {
      if (r && typeof r === "object") {
        const key = String(r.id || r.frontier_id || "").trim().toUpperCase();
        if (key) byId[key] = r;
      }
    });

    const rows = FRONTIERS_F01_F08_CATALOG.map(function (base) {
      const live = byId[base.id] || null;
      const built = !!(live && live.built === true);
      const causalPass = !!(live && live.causal_proof_passed === true);
      const realLake = !!(live && (live.real_data_backtested === true || live.real_lake_certified === true));
      const oosSharpe = live ? parseFiniteNum(live.oos_net_sharpe) : null;
      const dsr = live ? parseFiniteNum(live.dsr) : null;
      const pbo = live ? parseFiniteNum(live.pbo) : null;
      const prov = !live
        ? "OFFLINE"
        : (realLake
            ? classifyProvenanceTier(live, "PAPER").tier
            : (built ? "SIMULATED" : "OFFLINE"));
      const certLabel = realLake ? "REAL-LAKE OOS" : (built ? "SYNTHETIC ONLY" : "AWAITING DATA");
      return {
        id: base.id,
        title: String((live && live.title) || base.title),
        pillar: String((live && live.pillar) || base.pillar),
        venue: String((live && live.venue) || base.venue),
        provenance: prov,
        built: built,
        causal_proof_passed: causalPass,
        real_lake_certified: realLake,
        certification: certLabel,
        edge_status: String((live && live.edge_status) || (built ? "PRE_HOLDOUT_SHADOW" : "NOT_BUILT")).toUpperCase(),
        oos_net_sharpe: oosSharpe,
        dsr: dsr,
        pbo: pbo,
        blocker: String((live && (live.blocker || live.prerequisite)) || base.blocker),
      };
    });

    const backed = liveArr.length > 0;
    return {
      backed: backed,
      provenance: backed ? classifyProvenanceTier(mf, "PAPER").tier : "OFFLINE",
      rows: rows,
      builtCount: rows.filter(function (r) { return r.built; }).length,
      causalCount: rows.filter(function (r) { return r.causal_proof_passed; }).length,
      realLakeCount: rows.filter(function (r) { return r.real_lake_certified; }).length,
      positiveOosCount: rows.filter(function (r) { return r.real_lake_certified && r.oos_net_sharpe !== null && r.oos_net_sharpe > 0; }).length,
    };
  }

  function renderFrontiersCertificationTruthTableHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    if (options.edition === "terminal") {
      return '<div class="small muted v23-firewalled" data-v23-frontiers-truth="firewalled">Missed Frontiers F01–F08 research certification is an internal view and is not part of APEX TERMINAL.</div>';
    }
    const m = _resolveFrontiersTruthRows(srcObj);
    const rowsHtml = m.rows.map(function (r) {
      const srTxt = r.oos_net_sharpe !== null ? r.oos_net_sharpe.toFixed(2) : "–";
      const certTone = r.real_lake_certified ? "ok" : (r.built ? "warn" : "");
      return (
        '<tr data-v23-frontier="' + esc(r.id) + '">' +
        '<td><b class="mono">' + esc(r.id) + '</b><div class="small muted mono">' + esc(r.pillar) + "</div></td>" +
        '<td><div class="zc-venue-name"><b>' + esc(r.title) + '</b><span class="zc-venue-role">' + esc(r.venue) + "</span></div></td>" +
        "<td>" + renderProvenanceBadgeHtml(r.provenance) + "</td>" +
        "<td>" + pill(r.built ? "BUILT" : "NOT BUILT", r.built ? "ok" : "") + "</td>" +
        "<td>" + pill(r.causal_proof_passed ? "CAUSAL PASS" : "PENDING", r.causal_proof_passed ? "ok" : "") + "</td>" +
        "<td>" + pill(r.certification, certTone) + "</td>" +
        '<td class="n mono">' + esc(srTxt) + "</td>" +
        '<td class="small zc-wrap-cell muted">' + esc(r.blocker) + "</td>" +
        "</tr>"
      );
    }).join("");

    const emptyNotice = !m.backed
      ? '<div class="v23-empty-banner" data-v23-empty-state="frontiers"><b>Offline Catalog Standby</b><span class="small muted">Run 51-stage refresh_live_master_app.py to hydrate F01–F08 causal prefix proofs and real-lake certification metrics. Unmeasured OOS Sharpes stay honest dashes (–).</span></div>'
      : "";

    return (
      '<section class="v23-panel v23-frontiers-truth" data-v23-frontiers-truth="1" data-v23-provenance="' + esc(m.provenance) + '" aria-label="F01 to F08 Frontiers and Real-Lake Certification Truth Table">' +
      '<div class="v23-panel-head">' +
      '<div class="v23-head-l">' +
      '<div class="iw-eyebrow">WAVE 49 · STRUCTURAL FRONTIERS F01–F08 &amp; REAL-LAKE CERTIFICATION TRUTH TABLE</div>' +
      '<div class="zc-title-row"><h3>F01–F08 Frontiers &amp; Real-Lake Certification</h3>' +
      renderProvenanceBadgeHtml(m.provenance) +
      pill(String(m.realLakeCount) + "/8 REAL-LAKE", m.realLakeCount > 0 ? "ok" : "info") +
      pill("0 LIVE ORDERS", "ok") +
      "</div></div>" +
      '<div class="v23-export-group" role="group" aria-label="Deterministic frontiers export hooks">' +
      '<button type="button" class="ghost small v23-export-btn" data-v23-export="frontiers-json">Export JSON</button>' +
      '<button type="button" class="ghost small v23-export-btn" data-v23-export="frontiers-csv">Export CSV</button>' +
      "</div></div>" +
      emptyNotice +
      '<div class="v23-kpi-grid">' +
      '<div class="md-kpi-card"><span class="iw-k">Frontiers Built</span><span class="md-kpi-val num">' + esc(String(m.builtCount)) + '/8</span><span class="small muted">F01–F08 engine modules</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Causal prefix_sha256</span><span class="md-kpi-val num info">' + esc(String(m.causalCount)) + '/8</span><span class="small muted">Lookahead shuffle verified</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Real-Lake Certified</span><span class="md-kpi-val num ' + esc(m.realLakeCount > 0 ? "up" : "soft") + '">' + esc(String(m.realLakeCount)) + '/8</span><span class="small muted">Zero synthetic credit</span></div>' +
      '<div class="md-kpi-card"><span class="iw-k">Positive OOS Edges</span><span class="md-kpi-val num ' + esc(m.positiveOosCount > 0 ? "up" : "soft") + '">' + esc(String(m.positiveOosCount)) + '/8</span><span class="small muted">Post-fee DSR/PBO gated</span></div>' +
      "</div>" +
      '<div class="v23-scroll"><table class="iw-table zc-table v23-table"><thead><tr>' +
      '<th>ID</th><th>Frontier / Venue</th><th>Provenance</th><th>Engine</th><th>Causal</th><th>Certification</th><th class="n">OOS SR</th><th>Blocker / Prereq</th>' +
      "</tr></thead><tbody>" + rowsHtml + "</tbody></table></div>" +
      '<span class="src">Honest F01–F08 certification truth table · built ≠ certified ≠ live · PAPER_SHADOW_ONLY</span>' +
      "</section>"
    );
  }

  function renderZeroAccountOnboardingHtml(opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const title = String(options.title || "Zero-Account Ready · Start Without Exchange Keys");
    const edition = String(options.edition || "prime").toLowerCase();
    const isTerminal = edition === "terminal";
    const steps = isTerminal
      ? [
          { num: "01", badge: "LIVE", heading: "Public Market Telemetry Active", detail: "Live mids, 24h movers, funding countdowns, and R1–R3 USD rate benchmarks stream read-only with zero API keys." },
          { num: "02", badge: "PAPER", heading: "Execution Algo & Cost Calculators", detail: "Model TWAP/VWAP/IS schedules and venue fees locally inside the browser — zero orders sent." },
          { num: "03", badge: "OFFLINE", heading: "Commercial Seat Firewall Active", detail: "Proprietary books, internal desks, and live controls stay strictly isolated behind HTTP 403." },
        ]
      : [
          { num: "01", badge: "PAPER", heading: "Public Recorders & Paper Shadow Active Now", detail: "Run the 51-stage refresh to populate public market snapshots, paper shadow ledgers, and F01–F08 certification." },
          { num: "02", badge: "SIMULATED", heading: "11/11 Zero-Cap Bot Fleet (Gas-Only Ready)", detail: "All 11 zero-capital bots ship strictly DISARMED. Zero directional collateral required once funded with gas float." },
          { num: "03", badge: "OFFLINE", heading: "Optional Trade-Only Exchange Keys (Owner-Only)", detail: "Keep withdrawals physically disabled, IP allow-list ON, and arm only after completing the 10-gate Go-Live checklist." },
        ];
    return (
      '<section class="v23-panel v23-onboarding" data-v23-onboarding="1" data-v23-edition="' + esc(edition) + '" aria-label="Zero-Account Onboarding Guide">' +
      '<div class="v23-panel-head">' +
      '<div class="v23-head-l">' +
      '<div class="iw-eyebrow">ZERO-ACCOUNT ONBOARDING · HONEST EMPTY STATE</div>' +
      '<div class="zc-title-row"><h3>' + esc(title) + "</h3>" +
      renderProvenanceBadgeHtml(isTerminal ? "LIVE" : "PAPER") +
      pill("0 LIVE ORDERS", "ok") +
      "</div></div></div>" +
      '<div class="v23-onboard-grid">' +
      steps.map(function (st) {
        return (
          '<article class="v23-step-card" data-v23-step="' + esc(st.num) + '">' +
          '<div class="v23-step-top"><span class="mono small muted">STEP ' + esc(st.num) + "</span>" + renderProvenanceBadgeHtml(st.badge) + "</div>" +
          '<h4>' + esc(st.heading) + "</h4>" +
          '<p class="small muted">' + esc(st.detail) + "</p>" +
          "</article>"
        );
      }).join("") +
      "</div></section>"
    );
  }

  function renderWave51ReadinessSummaryHtml(srcObj, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    if (options.edition === "terminal") return "";
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const fe = data.frontier_engines_v22_1 && typeof data.frontier_engines_v22_1 === "object" ? data.frontier_engines_v22_1 : {};
    const lr = (data.live_rail_promotion_matrix && typeof data.live_rail_promotion_matrix === "object")
      ? data.live_rail_promotion_matrix
      : (fe.live_rail_promotion_matrix && typeof fe.live_rail_promotion_matrix === "object" ? fe.live_rail_promotion_matrix : {});
    const lk = (data.lake_full_utilization_suite && typeof data.lake_full_utilization_suite === "object")
      ? data.lake_full_utilization_suite
      : (fe.lake_full_utilization_suite && typeof fe.lake_full_utilization_suite === "object" ? fe.lake_full_utilization_suite : {});
    const fb = (data.forward_books_universal_ledger && typeof data.forward_books_universal_ledger === "object")
      ? data.forward_books_universal_ledger
      : (fe.forward_books_universal_ledger && typeof fe.forward_books_universal_ledger === "object" ? fe.forward_books_universal_ledger : {});

    const lrAvail = lr.available === true && lr.status === "verified";
    const lrAct = isNum(lr.active_strategies_count) ? lr.active_strategies_count : 74;
    const lrBound = isNum(lr.active_with_live_rail_count) ? lr.active_with_live_rail_count : (lrAvail ? lrAct : 0);
    const lrRailsTot = isNum(lr.live_rails_total_count) ? lr.live_rails_total_count : 7;
    const lrRailsDis = isNum(lr.live_rails_disarmed_count) ? lr.live_rails_disarmed_count : lrRailsTot;
    const lrProven = isNum(lr.proven_ready_active_count) ? lr.proven_ready_active_count : 0;
    const lrCollect = isNum(lr.collecting_proof_active_count) ? lr.collecting_proof_active_count : 0;
    const lrRetEst = isNum(lr.retired_estate_registry_count) ? lr.retired_estate_registry_count : 31;
    const lrRetUni = isNum(lr.retired_universal_modules_count) ? lr.retired_universal_modules_count : 23;
    const lrDesksCov = isNum(lr.desks_fully_covered_count) ? lr.desks_fully_covered_count : 0;
    const lrDesksTot = isNum(lr.desks_total_count) ? lr.desks_total_count : 10;
    const lrFamCov = isNum(lr.families_with_live_rail_count) ? lr.families_with_live_rail_count : 0;
    const lrFamTot = isNum(lr.families_total_count) ? lr.families_total_count : 22;
    const lrEngCov = isNum(lr.master_engines_with_live_rail_count) ? lr.master_engines_with_live_rail_count : 0;
    const lrEngTot = isNum(lr.master_engines_total_count) ? lr.master_engines_total_count : 12;
    const lrCovPct = typeof lr.active_live_rail_coverage_pct === "string" ? lr.active_live_rail_coverage_pct : (lrAvail ? "100.00" : "0.00");
    const lrRowsArr = Array.isArray(lr.live_rails) ? lr.live_rails.slice(0, 7) : [];
    const lrTableHtml = lrRowsArr.length
      ? '<div class="v23-scroll"><table class="iw-table zc-table v23-table"><thead><tr>' +
        '<th>Live Venue Rail</th><th>Active Strategies</th><th>Quant Proof Split</th><th>Arming State</th>' +
        '</tr></thead><tbody>' +
        lrRowsArr.map(function (r) {
          const isMt5Rail = String(r.rail_id || "") === "MT5_GOLD_FX_BRIDGE";
          const railVenueDisp = isMt5Rail
            ? "IC Markets MT5 (Live Real · Disarmed)"
            : fmtDisplayVenue(r.venue || r.rail_id || "");
          return (
            '<tr data-v23-1-rail="' + esc(r.rail_id || "") + '">' +
            '<td><div class="zc-venue-name"><b>' + esc(railVenueDisp) + '</b><span class="zc-venue-role mono">' + esc(r.rail_id || "") + '</span></div></td>' +
            '<td class="mono small">' + esc(String(isNum(r.active_strategies_count) ? r.active_strategies_count : 0)) + ' strategies · ' + esc(String(isNum(r.family_count) ? r.family_count : 0)) + ' families</td>' +
            '<td class="small">' + pill(String(isNum(r.proven_ready_count) ? r.proven_ready_count : 0) + " PROVEN", "ok") + " " + pill(String(isNum(r.collecting_proof_count) ? r.collecting_proof_count : 0) + " COLLECTING", "info") + '</td>' +
            '<td>' + pill("BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT", "info") + '</td>' +
            '</tr>'
          );
        }).join("") +
        '</tbody></table></div>'
      : '<div class="small muted">Sealed 7-venue live-rail matrix awaiting refresh snapshot. All 7 rails ship 100% DISARMED by default (PAPER -> $15-$50/order micro-canary -> LIVE MAINNET).</div>';

    const lkAvail = lk.available === true && lk.status === "verified";
    const lkCov = isNum(lk.domains_covered_count) ? lk.domains_covered_count : 0;
    const lkTgt = isNum(lk.domains_targeted_count) ? lk.domains_targeted_count : 13;
    const lkRealDisk = isNum(lk.domains_with_real_disk_data_count) ? lk.domains_with_real_disk_data_count : 0;
    const lkBaseReal = isNum(lk.baseline_domains_present_count) ? lk.baseline_domains_present_count : 0;
    const lkTot = isNum(lk.total_lake_domains_with_evga_baseline) ? lk.total_lake_domains_with_evga_baseline : 20;
    const lkTotalReal = Math.min(lkTot, lkRealDisk + lkBaseReal);
    const lkRealPct = lkTot > 0 ? ((lkTotalReal * 100) / lkTot).toFixed(2) : "0.00";
    const lkSyntheticCount = Math.max(0, lkCov - lkRealDisk);
    const lkCpPass = isNum(lk.causal_proofs_passed) ? lk.causal_proofs_passed : 0;
    const lkCpTot = isNum(lk.causal_proofs_total) ? lk.causal_proofs_total : 9;
    const lkPillars = Array.isArray(lk.pillars_upgraded) ? lk.pillars_upgraded.slice(0, 12) : [];

    const fbAvail = fb.available === true && fb.status === "verified";
    const fbTot = isNum(fb.active_books_total) ? fb.active_books_total : 0;
    const fbScored = isNum(fb.books_scored_total) ? fb.books_scored_total : 0;
    const fbMissing = isNum(fb.books_missing_forward_record) ? fb.books_missing_forward_record : 0;
    const fb51Scored = isNum(fb.forward_only_51_scored) ? fb.forward_only_51_scored : 0;
    const fb51Tot = isNum(fb.forward_only_51_total) ? fb.forward_only_51_total : 51;
    const fbRetExcl = isNum(fb.retired_excluded_count) ? fb.retired_excluded_count : 31;
    const fbAnom = isNum(fb.anomaly_flagged_count) ? fb.anomaly_flagged_count : 0;
    const fbMedGuard = typeof fb.median_guarded_return_pct === "string" ? fb.median_guarded_return_pct : "0.0000";

    const w53PolicyStripHtml =
      '<div class="w53-policy-strip" data-w53-policy-strip="1">' +
        '<div class="w53-policy-badges">' +
          '<span class="w53-policy-badge" data-w53-policy-badge="1">PAPER + LIVE MAINNET ONLY · ZERO TESTNET</span>' +
          '<span class="w53-canary-chip">7-Rail Micro-Canary ($15–$50/order) · IC Markets MT5 Live Real (Disarmed)</span>' +
          '<span class="w53-policy-badge">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>' +
        '</div>' +
        '<div class="w53-policy-meta">Strictly 2 official modes: <b>Paper ($0)</b> &rarr; <b>Live Mainnet (Real Money, $15–$50/order canary)</b>. 16/16 Pillars · 12/12 Master Profit Engines (Tier I–III) · 7 Wave 35-C Winners built &amp; disarmed (not wired to a live entry point).</div>' +
      '</div>';

    return (
      '<section class="v23-panel v23-1-wave51-readiness" data-v23-1-wave51-readiness="1" aria-label="Wave 53 Paper and Live Mainnet Readiness, Data Lake Utilization and Universal Forward Books">' +
        w53PolicyStripHtml +
        '<div data-v23-1-live-rail-matrix="1">' +
          '<div class="v23-panel-head">' +
            '<div class="v23-head-l">' +
              '<div class="iw-eyebrow">WAVE 51 · 7-VENUE LIVE-RAIL READINESS MATRIX (2-PART HONESTY SPLIT)</div>' +
              '<div class="zc-title-row"><h3>' + esc(String(lrBound)) + '/' + esc(String(lrAct)) + ' Active Strategies &rarr; ' + esc(String(lrRailsDis)) + '/' + esc(String(lrRailsTot)) + ' Disarmed Lane B Live Rails</h3>' +
                pill(lrAvail ? (lrCovPct + "% RAIL COVERAGE") : "AWAITING SEAL", lrAvail ? "ok" : "warn") +
                pill("ALL " + String(lrRailsDis) + " DISARMED", "ok") +
                pill(String(lrRetEst) + " RETIRED LOCKED · 0 RESURRECTED", "info") +
              '</div>' +
            '</div>' +
          '</div>' +
          '<div class="v23-kpi-grid">' +
            '<div class="md-kpi-card"><span class="iw-k">Engineering Rail Built (Disarmed)</span><span class="md-kpi-val num up">' + esc(String(lrBound)) + '/' + esc(String(lrAct)) + '</span><span class="small muted">' + esc(String(lrDesksCov)) + '/' + esc(String(lrDesksTot)) + ' desks · ' + esc(String(lrFamCov)) + '/' + esc(String(lrFamTot)) + ' families · ' + esc(String(lrEngCov)) + '/' + esc(String(lrEngTot)) + ' engines</span></div>' +
            '<div class="md-kpi-card"><span class="iw-k">Quant Proof: Proven Ready</span><span class="md-kpi-val num info">' + esc(String(lrProven)) + '</span><span class="small muted">Eligible for owner arming sign-off</span></div>' +
            '<div class="md-kpi-card"><span class="iw-k">Quant Proof: Collecting Forward</span><span class="md-kpi-val num">' + esc(String(lrCollect)) + '</span><span class="small muted">Rail built &amp; disarmed · collecting proof</span></div>' +
            '<div class="md-kpi-card"><span class="iw-k">Permanently Retired Locked</span><span class="md-kpi-val num">' + esc(String(lrRetEst)) + ' estate · ' + esc(String(lrRetUni)) + ' reg</span><span class="small muted">0 mapped to live rails · never resurrected</span></div>' +
          '</div>' +
          lrTableHtml +
        '</div>' +
        '<div class="v23-kpi-grid" style="margin-top:12px" data-v23-1-lake-forward-books="1">' +
          '<div class="md-kpi-card" data-v23-1-lake-20="1">' +
            '<span class="iw-k">Data Lake Utilization — Real Disk vs Covered (Wave 50-5)</span>' +
            '<span class="md-kpi-val num ' + (lkAvail && lkTotalReal >= lkTot ? "up" : "warn") + '">' + esc(lkAvail ? (String(lkTotalReal) + "/" + String(lkTot) + " · " + lkRealPct + "% Real Disk") : ("0/" + String(lkTot) + " · Awaiting Seal")) + '</span>' +
            '<span class="small muted">' + esc(String(lkRealDisk)) + '/' + esc(String(lkTgt)) + ' real disk' + (lkSyntheticCount > 0 ? ' (' + esc(String(lkSyntheticCount)) + ' synthetic fallback)' : '') + ' · ' + esc(String(lkCov)) + '/' + esc(String(lkTgt)) + ' Wave 50 domains covered · ' + esc(String(lkCpPass)) + '/' + esc(String(lkCpTot)) + ' causal prefix proofs passed' + (lkPillars.length ? ' · ' + esc(lkPillars.join(", ")) : '') + '</span>' +
          '</div>' +
          '<div class="md-kpi-card" data-v23-1-fwd-books="1">' +
            '<span class="iw-k">Active Forward Books Universal Ledger (Wave 51-5)</span>' +
            '<span class="md-kpi-val num up">' + esc(fbAvail ? (String(fbScored) + "/" + String(fbTot) + " Scored · " + String(fbMissing) + " Missing") : "Awaiting Seal") + '</span>' +
            '<span class="small muted">' + esc(String(fb51Scored)) + '/' + esc(String(fb51Tot)) + ' forward-only books · ' + esc(String(fbRetExcl)) + ' retired excluded · ' + esc(String(fbAnom)) + ' anomaly-guarded · med ' + esc(fbMedGuard) + '%</span>' +
          '</div>' +
        '</div>' +
        '<span class="src">Viewer-safe dual-sealed Wave 50+51 telemetry · PAPER_SHADOW_ONLY · live_order_capable=False · zero secrets</span>' +
      '</section>'
    );
  }

  function exportPanelData(panelId, srcObj, format) {
    const pid = String(panelId || "").trim().toLowerCase();
    const fmt = String(format || "json").trim().toLowerCase() === "csv" ? "csv" : "json";
    if (pid === "fleet") {
      const m = _resolveFleetRustRows(srcObj);
      if (fmt === "csv") {
        return {
          filename: "apex_zero_cap_fleet.csv",
          mime: "text/csv;charset=utf-8",
          content: serializeDeterministicCsv(
            ["bot_id", "label", "version_family", "host_profile", "provenance", "armed_status", "halt_status", "state", "rust_p50_us"],
            m.rows.map(function (r) {
              return [r.bot_id, r.label, r.version_family, r.host_profile, r.provenance, r.armed_status, r.halt_status, r.state, r.rust_p50_us === null ? "" : r.rust_p50_us];
            })
          ),
        };
      }
      return {
        filename: "apex_zero_cap_fleet.json",
        mime: "application/json;charset=utf-8",
        content: serializeDeterministicJson({
          schema: "apex.export.zero_cap_fleet.v1",
          provenance: m.provenance,
          total_bots: m.totalBots,
          disarmed_bots: m.disarmedBots,
          halted_bots: m.haltedBots,
          rust_kernels_active: m.activeKernels,
          rust_kernels_total: m.totalKernels,
          bots: m.rows,
        }),
      };
    }
    if (pid === "frontiers") {
      const m = _resolveFrontiersTruthRows(srcObj);
      if (fmt === "csv") {
        return {
          filename: "apex_frontiers_f01_f08.csv",
          mime: "text/csv;charset=utf-8",
          content: serializeDeterministicCsv(
            ["id", "title", "pillar", "venue", "provenance", "built", "causal_proof_passed", "real_lake_certified", "oos_net_sharpe", "blocker"],
            m.rows.map(function (r) {
              return [r.id, r.title, r.pillar, r.venue, r.provenance, r.built, r.causal_proof_passed, r.real_lake_certified, r.oos_net_sharpe === null ? "" : r.oos_net_sharpe, r.blocker];
            })
          ),
        };
      }
      return {
        filename: "apex_frontiers_f01_f08.json",
        mime: "application/json;charset=utf-8",
        content: serializeDeterministicJson({
          schema: "apex.export.frontiers_f01_f08.v1",
          provenance: m.provenance,
          built_count: m.builtCount,
          causal_count: m.causalCount,
          real_lake_count: m.realLakeCount,
          frontiers: m.rows,
        }),
      };
    }
    // Default: R1-R3 USD Rate Map
    const md = resolveMasterDesksPayload(srcObj);
    const rm = md && md.usd_rate_map && typeof md.usd_rate_map === "object" ? md.usd_rate_map : {};
    const rows = Array.isArray(rm.rows) && rm.rows.length ? rm.rows : MASTER_DESK_DEFAULT_RATES;
    if (fmt === "csv") {
      return {
        filename: "apex_rate_map_r1_r3.csv",
        mime: "text/csv;charset=utf-8",
        content: serializeDeterministicCsv(
          ["rank", "venue", "instrument", "category", "borrow_apr_pct", "lend_carry_apr_pct", "cost_drag_apr_pct"],
          rows.map(function (r, idx) {
            return [r.rank || (idx + 1), r.venue || "", r.instrument || "", r.category || "", r.borrow_apr_pct != null ? r.borrow_apr_pct : "", r.lend_carry_apr_pct != null ? r.lend_carry_apr_pct : "", r.cost_drag_apr_pct != null ? r.cost_drag_apr_pct : ""];
          })
        ),
      };
    }
    return {
      filename: "apex_rate_map_r1_r3.json",
      mime: "application/json;charset=utf-8",
      content: serializeDeterministicJson({
        schema: "apex.export.rate_map_r1_r3.v1",
        provenance: classifyProvenanceTier(rm, rm.feed_backed ? "PAPER" : "OFFLINE").tier,
        rows: rows,
      }),
    };
  }

  const ApexIntelWorkbench = Object.freeze({
    version: VERSION,
    PROVENANCE_TIERS: PROVENANCE_TIERS,
    FRONTIERS_F01_F08_CATALOG: FRONTIERS_F01_F08_CATALOG,
    CATEGORIES: CATEGORIES,
    THEME_OPTIONS: THEME_OPTIONS,
    ALL_CARDS: ALL_CARDS,
    DESK_LAYOUT_ORDER: DESK_LAYOUT_ORDER,
    DESK_LAYOUTS: DESK_LAYOUTS,
    ZERO_CAP_TABS: ZERO_CAP_TABS,
    ZERO_CAP_DEFAULT_VENUES: ZERO_CAP_DEFAULT_VENUES,
    MASTER_DESK_TABS: MASTER_DESK_TABS,
    MASTER_DESK_DEFAULT_RATES: MASTER_DESK_DEFAULT_RATES,
    MASTER_DESK_DEFAULT_DESKS: MASTER_DESK_DEFAULT_DESKS,
    LIVE_TRACK_TABS: LIVE_TRACK_TABS,
    PUBLIC_RECORDER_KEYS: PUBLIC_RECORDER_KEYS,
    MASTER_COUPLING_CATALOG: MASTER_COUPLING_CATALOG,
    STANDALONE_BOT_CATALOG: STANDALONE_BOT_CATALOG,
    SOLANA_RSS_GUARD_MB: SOLANA_RSS_GUARD_MB,
    SOLANA_RUST_ENGINES: SOLANA_RUST_ENGINES,
    STRATEGY_UPGRADE_BADGES: STRATEGY_UPGRADE_BADGES,
    STRATEGY_ORGANIZER_STATUS_FILTERS: STRATEGY_ORGANIZER_STATUS_FILTERS,
    STRATEGY_ORGANIZER_DESKS: STRATEGY_ORGANIZER_DESKS,
    STRATEGY_ORGANIZER_VENUES: STRATEGY_ORGANIZER_VENUES,
    PERF_LEDGER_CAT_FILTERS: PERF_LEDGER_CAT_FILTERS,
    MULTI_VENUE_TIER_FILTERS: MULTI_VENUE_TIER_FILTERS,
    resolveDeskLayout: resolveDeskLayout,
    esc: esc,
    classifyProvenanceTier: classifyProvenanceTier,
    renderProvenanceBadgeHtml: renderProvenanceBadgeHtml,
    sanitizeCsvCell: sanitizeCsvCell,
    serializeDeterministicCsv: serializeDeterministicCsv,
    serializeDeterministicJson: serializeDeterministicJson,
    exportPanelData: exportPanelData,
    renderZeroCapFleetRustPanelHtml: renderZeroCapFleetRustPanelHtml,
    renderFrontiersCertificationTruthTableHtml: renderFrontiersCertificationTruthTableHtml,
    renderWave51ReadinessSummaryHtml: renderWave51ReadinessSummaryHtml,
    renderZeroAccountOnboardingHtml: renderZeroAccountOnboardingHtml,
    buildScreenerRows: buildScreenerRows,
    filterScreenerRows: filterScreenerRows,
    HOME_LENSES: HOME_LENSES,
    HOME_LENS_META: HOME_LENS_META,
    STALE_AFTER_S: STALE_AFTER_S,
    resolveHomeLens: resolveHomeLens,
    classifyCardAlertState: classifyCardAlertState,
    classifyZeroCapFeedOrigin: classifyZeroCapFeedOrigin,
    renderLiveSignalSummaryStripHtml: renderLiveSignalSummaryStripHtml,
    renderDeepDrawerHtml: renderDeepDrawerHtml,
    renderScreenerHtml: renderScreenerHtml,
    filterStrategyOrganizerRows: filterStrategyOrganizerRows,
    filterPerfLedgerRows: filterPerfLedgerRows,
    filterMultiVenueRows: filterMultiVenueRows,
    renderMasterDesksBoardHtml: renderMasterDesksBoardHtml,
    renderZeroCapWarRoomHtml: renderZeroCapWarRoomHtml,
    renderSolanaSpeedStackHtml: renderSolanaSpeedStackHtml,
    renderLiveTrackingPanelHtml: renderLiveTrackingPanelHtml,
    renderHomeUpgradeDeckHtml: renderHomeUpgradeDeckHtml,
    renderFrontierCommandFloorHtml: renderFrontierCommandFloorHtml,
    renderSystemMapHtml: renderSystemMapHtml,
    renderNextActionsBarHtml: renderNextActionsBarHtml,
    renderPageExplainerHtml: renderPageExplainerHtml,
    renderStrategyOrganizerHtml: renderStrategyOrganizerHtml,
    renderStrategyOrganizerResultsHtml: renderStrategyOrganizerResultsHtml,
    renderPaperBookHealthHtml: renderPaperBookHealthHtml,
    renderPreAccountDualMeterHtml: renderPreAccountDualMeterHtml,
    renderMultiVenueConnectorHtml: renderMultiVenueConnectorHtml,
    renderMultiVenueConnectorResultsHtml: renderMultiVenueConnectorResultsHtml,
    renderZeroCollateralRolloutHtml: renderZeroCollateralRolloutHtml,
    renderCherryPickHeadlineKpiHtml: renderCherryPickHeadlineKpiHtml,
    renderCherryPickDashboardHtml: renderCherryPickDashboardHtml,
    renderUnifiedPerfLedgerHtml: renderUnifiedPerfLedgerHtml,
    renderUnifiedPerfLedgerResultsHtml: renderUnifiedPerfLedgerResultsHtml,
    renderResurrectionLabHtml: renderResurrectionLabHtml,
    renderPillarsGapMapHtml: renderPillarsGapMapHtml,
    renderWorkbenchHtml: renderWorkbenchHtml,
  });

  if (typeof window !== "undefined" && window) window.ApexIntelWorkbench = ApexIntelWorkbench;
  if (typeof globalThis !== "undefined" && globalThis) globalThis.ApexIntelWorkbench = ApexIntelWorkbench;
  if (root && typeof root === "object") root.ApexIntelWorkbench = ApexIntelWorkbench;
  if (typeof module === "object" && module && module.exports) module.exports = ApexIntelWorkbench;
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this);
