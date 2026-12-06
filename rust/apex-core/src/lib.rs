//! apex_core: the parts of APEX where a systems language is the right tool.
//!
//!   fixed      Price and Qty, i64 at 10^8, and an exact decimal for rounding to them
//!   hl         Hyperliquid's tick, lot and minimum-notional rules (ccxt's arithmetic, exactly)
//!   book       L2 book from snapshots and deltas, with gap and order marks, and a state hash
//!   tape       replay of the recorded book tape (data/hl/tape/book)
//!   pynum      Python and numpy float arithmetic, reproduced so the ported research kernels match the Python bit for bit
//!   flow_mm    flow_mm.py's fill simulator and depth feature (also xyz_mm's)
//!   maker_exec maker_exec.py's queue-position fill model
//!   engine     the matching-engine prototype for Intafaced's exchange
//!   speed_stack integer hot-path kernels: Meme Shield bitmask, Jito bundle EV, Hyperliquid ALO maker price
//!   solana_amm exact integer Solana AMM quotes (CLMM ticks, DLMM bins, CPMM), cycle prescreen and optimal flash borrow
//!   multichain_amm exact integer multi-chain AMM quotes (EVM V3/V4 Q96, Curve StableSwap-NG, WOOFi sPMM, Sui DeepBook CLOB) and mixed cycle borrow
//!   fleet_kernels exact integer fleet decision kernels: OZ ERC-4626 previews + Pendle PT implied APR + Pyth/Chainlink lag edge, PGA Nash tip, HyperCore vs HyperEVM arb
//!   stage_kernels Stage 1-7 kernels: SOR split, center-book netting, BS + SVI greeks, Uniswap V3 range math, Dutch book + Kelly, Atom OEV bid + Felix batch
//!   w67max_kernels Wave 67-Max twins: Curve StableSwap-NG get_dy, split-swap water-fill, multi-hop cycle pre-filter + flash sizer
//!   py         the Python module (feature "python", built by maturin)
//!
//! Nothing here sends an order, holds a key or opens a connection.

pub mod book;
pub mod engine;
pub mod fixed;
pub mod fleet_kernels;
pub mod flow_mm;
pub mod hl;
pub mod maker_exec;
pub mod multichain_amm;
pub mod pynum;
pub mod solana_amm;
pub mod speed_stack;
pub mod stage_kernels;
pub mod tape;
pub mod w67max_kernels;

#[cfg(feature = "python")]
mod py;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
