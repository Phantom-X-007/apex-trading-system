/**
 * Strict TypeScript declarations for @apex-terminal/sdk v1.2.0
 * Commercial Read-Only JavaScript / TypeScript SDK for APEX TERMINAL.
 */

export declare const SDK_VERSION: "1.2.0";

export declare const LICENSED_ALLOWED_PATHS: readonly [
  "/api/ping",
  "/api/candles",
  "/api/depth",
  "/api/options",
  "/api/stream",
  "/api/apex2",
  "/api/overview",
];

export declare const ALLOWED_INTERVALS: readonly ["15m", "1h", "4h", "1d"];
export declare const RETRYABLE_STATUS_CODES: readonly [502, 503, 504];
export declare const MAX_RESPONSE_BYTES: number;
export declare const MODEL_PROVENANCE: "MODEL_ESTIMATE_NOT_A_QUOTE";
export declare const ALGO_IDS: readonly ["twap", "vwap", "is", "pov", "iceberg", "sor"];

export type LicensedEndpointPath = (typeof LICENSED_ALLOWED_PATHS)[number];
export type CandleInterval = (typeof ALLOWED_INTERVALS)[number];
export type AlgoId = (typeof ALGO_IDS)[number] | "TWAP" | "VWAP" | "IS" | "POV" | "ICEBERG" | "SOR";
export type AlgoUrgency = "passive" | "balanced" | "aggressive";
export type AlgoAsset = "BTC" | "ETH" | "SOL" | "HYPE";

export interface ApexClientErrorOptions {
  statusCode?: number | null;
  endpoint?: string | null;
  attempts?: number;
  retryable?: boolean;
  code?: string;
}

export declare class ApexClientError extends Error {
  readonly code: string;
  readonly statusCode: number | null;
  readonly endpoint: string | null;
  readonly attempts: number;
  readonly retryable: boolean;
  constructor(message: string, options?: ApexClientErrorOptions);
}

export declare class ApexIpFirewallError extends Error {
  readonly code: "APEX_IP_FIREWALL_BLOCKED";
  readonly path: string;
  readonly reason: string;
  constructor(path: string, reason: string);
}

export interface TerminalClientOptions {
  baseUrl: string;
  token?: string;
  timeoutMs?: number;
  maxRetries?: number;
  backoffMs?: number;
  userAgent?: string;
  fetchImpl?: typeof globalThis.fetch;
  fetch?: typeof globalThis.fetch;
  sleepImpl?: (ms: number) => Promise<void>;
}

export interface RequestOptions {
  signal?: AbortSignal;
}

export interface PingResponse {
  app: "apex-control-center";
  version: string;
  now?: string;
  started?: string | null;
  app_build?: number;
  code_changed_since_start?: boolean;
  warm_last_ok?: string | null;
  last_error?: string | null;
}

export type CandleBar = [
  t_ms: number,
  open: number,
  high: number,
  low: number,
  close: number,
  volume: number,
];

export interface CandlesOkResponse {
  ok: true;
  coin: string;
  interval: CandleInterval | string;
  candles: CandleBar[];
  at?: string;
  source?: string;
  edition?: "terminal";
}

export interface CandlesErrorResponse {
  ok: false;
  coin: string;
  interval: CandleInterval | string;
  error: string;
  at?: string;
  source?: string;
  edition?: "terminal";
}

export type CandlesResponse = CandlesOkResponse | CandlesErrorResponse;

export type OrderBookLevel = [price: number, size: number];

export interface MicrostructureWall {
  px: number;
  usd: number;
  distance_bp: number;
}

export interface MicrostructureBlock {
  available: boolean;
  reason: string | null;
  band_bp: number;
  mid: number | null;
  microprice: number | null;
  microprice_skew_bp: number | null;
  imbalance_top: number | null;
  imbalance_25bp: number | null;
  bid_usd_25bp: number | null;
  ask_usd_25bp: number | null;
  largest_bid_wall: MicrostructureWall | null;
  largest_ask_wall: MicrostructureWall | null;
}

export interface ImpactLeg {
  vwap: number | null;
  slippage_bp: number | null;
  impact_vs_touch_bp: number | null;
  fill_pct: number;
  filled_usd: number;
  filled_qty: number;
  levels_consumed: number;
  worst_px: number | null;
  partial: boolean;
}

export interface ImpactRow {
  size_usd: number;
  buy: ImpactLeg;
  sell: ImpactLeg;
  buy_vwap: number | null;
  buy_slippage_bp: number | null;
  buy_fill_pct: number;
  sell_vwap: number | null;
  sell_slippage_bp: number | null;
  sell_fill_pct: number;
  avg_slippage_bp: number | null;
}

export interface DepthCurvePoint {
  px: number;
  sz: number;
  usd: number;
  cum_sz: number;
  cum_usd: number;
  dist_bp: number | null;
}

export interface DepthCurve {
  mid: number | null;
  bids: DepthCurvePoint[];
  asks: DepthCurvePoint[];
  max_cum_usd: number;
}

export interface BookAnalytics {
  best_bid: number | null;
  best_ask: number | null;
  best_bid_sz: number | null;
  best_ask_sz: number | null;
  mid: number | null;
  spread_usd: number | null;
  spread_bp: number | null;
  crossed: boolean;
  micro_price: number | null;
  obi_1: number;
  obi_5: number;
  obi_20: number;
  bid_depth_usd: number;
  ask_depth_usd: number;
  bid_levels: number;
  ask_levels: number;
  kyle_lambda_bp_per_100k: number | null;
  impact_table: ImpactRow[];
  depth_curve: DepthCurve;
  microstructure: MicrostructureBlock;
}

export interface DepthOkResponse {
  ok: true;
  coin: string;
  bids: OrderBookLevel[];
  asks: OrderBookLevel[];
  at?: string;
  source?: string;
  analytics?: BookAnalytics;
  microstructure: MicrostructureBlock;
  edition?: "terminal";
}

export interface DepthErrorResponse {
  ok: false;
  coin: string;
  error: string;
  at?: string;
  source?: string;
  microstructure: MicrostructureBlock;
  edition?: "terminal";
}

export type DepthResponse = DepthOkResponse | DepthErrorResponse;

export interface SviParams {
  a: number;
  b: number;
  rho: number;
  m: number;
  sigma: number;
}

export interface OptionsTermMetrics {
  atm_iv: number;
  iv_25c: number;
  iv_25p: number;
  iv_15p: number;
  rr25: number;
  bf25: number;
  strike_25c: number;
  strike_25p: number;
  strike_15p: number;
  k_25c: number;
  k_25p: number;
  k_15p: number;
  atm_skew_slope: number;
  atm_curvature: number;
}

export interface OptionsTermSlice {
  tte_days: number;
  tte_years: number;
  forward: number;
  butterfly_arb_free: boolean;
  fit_rmse_iv: number;
  svi_params: SviParams;
  metrics: OptionsTermMetrics;
}

export interface OptionsSurfacePoint {
  k: number;
  strike: number;
  total_variance: number;
  iv: number;
  butterfly_g: number;
  option_type: "call" | "put";
  delta: number;
  gamma: number;
  vega: number;
  theta_daily: number;
}

export interface OptionsSurfaceSlice {
  tte_days: number;
  forward: number;
  points: OptionsSurfacePoint[];
}

export interface StaticArbitrageCheck {
  is_arbitrage_free: boolean;
  butterfly_ok: boolean;
  calendar_ok: boolean;
  min_g_value: number;
  min_g_k: number;
  min_calendar_dw: number;
  min_calendar_k: number;
  max_lee_wing_slope: number;
  violations: string[];
}

export interface OptionsSafetyInvariants {
  paper_shadow_only: true;
  live_order_capable: false;
  no_mid_fills: boolean;
  zero_network_io: boolean;
}

export interface OptionsSurfaceResponse {
  available?: boolean;
  schema_version?: string;
  tab?: string;
  mode?: string;
  execution_mode?: string;
  paper_shadow_only?: boolean;
  live_order_capable: false;
  venue?: string;
  venue_fee_verified?: boolean;
  honest_banner?: string;
  underlying?: string;
  spot?: number;
  as_of_ms?: number;
  as_of_utc?: string;
  surface_grid?: OptionsSurfaceSlice[];
  term_structure?: OptionsTermSlice[];
  static_arbitrage?: StaticArbitrageCheck;
  safety_invariants?: OptionsSafetyInvariants;
  edition?: "terminal";
  [key: string]: unknown;
}

export interface MoverRow {
  coin: string;
  ch: number;
  px: number;
  vol: number;
}

export interface Movers24hResponse {
  up: MoverRow[];
  down: MoverRow[];
  of: number;
}

export interface UsdRateRow {
  rank?: number;
  category?: string;
  venue?: string;
  instrument?: string;
  tenor?: string;
  mid_apr_pct?: number | null;
  borrow_apr_pct?: number | null;
  lend_carry_apr_pct?: number | null;
  available_liquidity_usd?: number | null;
  is_offshore?: boolean;
}

export interface UsdRateMap {
  status?: string;
  feed_backed?: boolean;
  cheapest_borrow_venue?: string | null;
  cheapest_borrow_instrument?: string | null;
  cheapest_borrow_apr_pct?: number | null;
  highest_yield_venue?: string | null;
  highest_yield_instrument?: string | null;
  highest_yield_apr_pct?: number | null;
  as_of_ms?: number | null;
  rows: UsdRateRow[];
}

export interface UsdRateMapResult extends UsdRateMap {
  available: boolean;
}

export interface MarketOverviewResponse {
  version: string;
  now: string;
  edition: "terminal";
  usd_rate_map: UsdRateMap | null;
}

export interface AssetContext {
  prev: number | null;
  mark: number | null;
  vol: number | null;
  fr: number | null;
  oi: number | null;
}

export interface StreamClock {
  funding_next_ms: number | null;
}

export interface MarketTickEvent {
  mids: { mainnet: Record<string, number> };
  mids_at: { mainnet: number | null };
  ctx: { mainnet: Record<string, AssetContext> };
  ctx_at: { mainnet: number | null };
  movers24: Movers24hResponse;
  top: string[];
  clock: StreamClock;
  edition: "terminal";
  seq?: number;
  at?: number;
}

export interface ParsedSseEvent {
  event: string;
  id: string | null;
  data: Record<string, unknown>;
  rawData: string;
}

export interface ParseSseChunkResult {
  events: ParsedSseEvent[];
  remainder: string;
}

export interface StreamMarketTicksOptions {
  maxEvents?: number | null;
  timeoutMs?: number;
  signal?: AbortSignal;
}

export interface ExecutionAlgoRequest {
  algo: AlgoId;
  notionalUsd: number;
  urgency?: AlgoUrgency;
  horizonMin?: number;
  asset?: AlgoAsset;
}

export interface ExecutionAlgoSlice {
  index: number;
  weight: number;
  cumulative: number;
  notional_usd: number;
}

export interface SorVenueSplit {
  id: string;
  name: string;
  weight_pct: number;
}

export interface ExecutionAlgoEstimate {
  provenance: "MODEL_ESTIMATE_NOT_A_QUOTE";
  order_capable: false;
  inputs: {
    algo: "TWAP" | "VWAP" | "IS" | "POV" | "ICEBERG" | "SOR";
    notional_usd: number;
    urgency: AlgoUrgency;
    horizon_min: number;
    asset: AlgoAsset;
  };
  participation_pct: number;
  participation_capped: boolean;
  maker_share_pct: number;
  impact_bps: number;
  fee_bps: number;
  spread_cost_bps: number;
  total_cost_bps: number;
  total_cost_usd: number;
  sweep_cost_bps: number;
  savings_bps: number;
  savings_usd: number;
  timing_risk_bps: number;
  slices: ExecutionAlgoSlice[];
  sor_split: SorVenueSplit[];
}

export interface OpenApiContractVerification {
  ok: boolean;
  openapi_version: string | null;
  spec_version: string | null;
  sdk_version: "1.2.0";
  endpoint_count: number;
  endpoints: LicensedEndpointPath[];
  violations: string[];
}

export declare function verifyOpenApiContract(spec: Record<string, unknown>): OpenApiContractVerification;
export declare function redactToken(text: unknown, token?: string): string;
export declare function validateBaseUrl(baseUrl: string): string;
export declare function checkLicensedEndpoint(path: string): LicensedEndpointPath;
export declare function parseSseChunk(
  chunk: string | Uint8Array,
  carry?: string | { remainder: string }
): ParseSseChunkResult;
export declare function estimateExecutionAlgo(params: ExecutionAlgoRequest): ExecutionAlgoEstimate;
export declare function estimateExecutionAlgo(
  algo: AlgoId,
  notionalUsd: number,
  urgency?: AlgoUrgency,
  horizonMin?: number,
  asset?: AlgoAsset
): ExecutionAlgoEstimate;

export declare class TerminalEditionClient {
  static readonly EDITION: "terminal";
  static readonly EDITION_NAME: "APEX TERMINAL";
  static readonly READ_ONLY: true;
  static readonly ALLOWED_METHODS: readonly ["GET"];

  readonly baseUrl: string;
  readonly edition: "terminal";

  constructor(options: TerminalClientOptions);

  toString(): string;

  static licensedEndpoints(): typeof LICENSED_ALLOWED_PATHS;
  static checkEndpoint(path: string): LicensedEndpointPath;
  static estimateExecutionAlgo(params: ExecutionAlgoRequest): ExecutionAlgoEstimate;
  static estimateExecutionAlgo(
    algo: AlgoId,
    notionalUsd: number,
    urgency?: AlgoUrgency,
    horizonMin?: number,
    asset?: AlgoAsset
  ): ExecutionAlgoEstimate;

  estimateExecutionAlgo(params: ExecutionAlgoRequest): ExecutionAlgoEstimate;
  estimateExecutionAlgo(
    algo: AlgoId,
    notionalUsd: number,
    urgency?: AlgoUrgency,
    horizonMin?: number,
    asset?: AlgoAsset
  ): ExecutionAlgoEstimate;

  getPing(options?: RequestOptions): Promise<PingResponse>;
  getCandles(coin: string, interval?: CandleInterval, options?: RequestOptions): Promise<CandlesResponse>;
  getDepth(coin: string, options?: RequestOptions): Promise<DepthResponse>;
  getMicrostructure(coin: string, options?: RequestOptions): Promise<MicrostructureBlock>;
  getOptionsSurface(options?: RequestOptions): Promise<OptionsSurfaceResponse>;
  getMovers24h(options?: RequestOptions): Promise<Movers24hResponse>;
  getUsdRateMap(options?: RequestOptions): Promise<UsdRateMapResult>;
  getMarketOverview(options?: RequestOptions): Promise<MarketOverviewResponse>;
  streamMarketTicks(options?: StreamMarketTicksOptions): AsyncGenerator<MarketTickEvent, void, void>;
}
