//! Fleet kernels (Wave 49 S2-B): exact integer decision kernels for the 11-bot fleet's EVM keepers.
//!
//!   erc4626_pendle_quote     OpenZeppelin ERC-4626 previewDeposit / previewMint / previewWithdraw / previewRedeem with the
//!                            virtual offset (totalSupply + 10^decimals_offset, totalAssets + 1) and OZ's rounding directions
//!                            (deposit & redeem floor, mint & withdraw ceil); an optional Pendle PT/SY simple implied APR and
//!                            discount-to-par spread; an optional Pyth (fast) vs Chainlink (slow) oracle-lag basis-point edge
//!                            check. Callers: oracle_rebase_bot, keepers_evm.
//!   pga_nash_tip_wei         Priority Gas Auction tip from the symmetric pure-strategy Nash equilibrium of a Tullock lottery
//!                            contest: k = competitors + 1 searchers, prize E = (gross EV - base gas) * inclusion probability,
//!                            equilibrium tip E * (k - 1) / k^2, capped at max_tip_share_bps of gross EV; fails closed
//!                            (should_bid = false, tip 0) on zero or negative EV.
//!   hypercore_evm_arb_quote  HyperCore perp/spot vs HyperEVM pool two-leg basis net EV in USD e6: per-leg fees in ppm (so
//!                            HyperCore's fractional-bps tiers are exact), adverse slippage on both legs, HyperEVM gas in wei
//!                            converted at the HYPE price, a min-profit floor; fails closed on zero, stale or skewed inputs.
//!
//! Integers only (u32/u64/u128/i64/i128 with exact 256-bit mul_div intermediates). Zero f32/f64, zero unsafe, zero wall clock
//! (every timestamp, including "now", is an argument), zero I/O, zero key or signing access. Rounding always favours the
//! cautious answer: outputs and proceeds round down, costs and required inputs round up, signed edges round toward minus
//! infinity, signed yields round toward zero (stated per field below).
//!
//! apex/core_bridge.py carries a bit-for-bit plain-int Python twin of every kernel and rust/apex-napi/fleet_twins.mjs an exact
//! JS BigInt twin; both dispatch here only when the build registers the kernel and `contract()` matches verbatim.

use std::fmt;

use crate::multichain_amm::{mul_div_ceil, mul_div_floor};

/// Bumped whenever any rule below changes. apex/core_bridge.py and rust/apex-napi/index.mjs check `contract()` verbatim.
pub const CONTRACT_VERSION: u32 = 1;

/// Basis-point and parts-per-million denominators.
pub const FK_BPS_DENOM: u128 = 10_000;
pub const FK_PPM_DENOM: u128 = 1_000_000;
/// 1e18 fixed point (ERC-4626 share price, Pendle rates, oracle prices, USD-per-base prices, wei per HYPE).
pub const FK_E18: u128 = 1_000_000_000_000_000_000;
/// USD amounts are reported in micro-dollars (1e6).
pub const FK_USD_E6: u128 = 1_000_000;
/// size_e18 * px_e18 / FK_NOTIONAL_DIVISOR = USD e6 (1e18 * 1e18 / 1e6 = 1e30); gas_wei * hype_px_e18 / 1e30 likewise.
pub const FK_NOTIONAL_DIVISOR: u128 = 1_000_000_000_000_000_000_000_000_000_000;
/// Pendle annualises over 365 days.
pub const FK_SECONDS_PER_YEAR: u128 = 31_536_000;
/// OpenZeppelin `_decimalsOffset()` bound accepted here (10^18 virtual shares at most).
pub const FK_ERC4626_MAX_DECIMALS_OFFSET: u32 = 18;
/// Most competitors one PGA evaluation accepts (O(1) bound; k^2 stays far inside u128).
pub const FK_PGA_MAX_COMPETITORS: u32 = 10_000;

const I128_MAX_U: u128 = i128::MAX as u128;
const I128_MIN_MAG: u128 = 1u128 << 127;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FleetError {
    /// A parameter out of range, zero where it must be positive, or a timestamp after `now`.
    Invalid(&'static str),
    /// A value does not fit its integer type.
    Overflow,
    /// A quote or oracle reading is older than its allowed age.
    Stale(&'static str),
    /// The Pendle market is at or past expiry: no implied yield exists.
    Expired,
}

impl fmt::Display for FleetError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FleetError::Invalid(what) => write!(f, "{what}"),
            FleetError::Overflow => write!(f, "overflow: a value does not fit its integer type"),
            FleetError::Stale(what) => write!(f, "stale: {what}"),
            FleetError::Expired => write!(f, "expired: the Pendle market is at or past expiry"),
        }
    }
}

impl std::error::Error for FleetError {}

fn floor_md(a: u128, b: u128, d: u128) -> Result<u128, FleetError> {
    mul_div_floor(a, b, d).ok_or(FleetError::Overflow)
}

fn ceil_md(a: u128, b: u128, d: u128) -> Result<u128, FleetError> {
    mul_div_ceil(a, b, d).ok_or(FleetError::Overflow)
}

/// +mag as i128, refused past i128::MAX.
fn pos_i128(mag: u128) -> Result<i128, FleetError> {
    if mag > I128_MAX_U {
        return Err(FleetError::Overflow);
    }
    Ok(mag as i128)
}

/// -mag as i128, refused past i128::MIN.
fn neg_i128(mag: u128) -> Result<i128, FleetError> {
    if mag > I128_MIN_MAG {
        return Err(FleetError::Overflow);
    }
    Ok(0i128.wrapping_sub_unsigned(mag))
}

fn signed(negative: bool, mag: u128) -> Result<i128, FleetError> {
    if negative {
        neg_i128(mag)
    } else {
        pos_i128(mag)
    }
}

/// floor(num * FK_BPS_DENOM / den) for a signed numerator and positive denominator (rounds toward minus infinity).
fn signed_bps_floor(num: i128, den: u128) -> Result<i128, FleetError> {
    if num >= 0 {
        pos_i128(floor_md(num as u128, FK_BPS_DENOM, den)?)
    } else {
        neg_i128(ceil_md(num.unsigned_abs(), FK_BPS_DENOM, den)?)
    }
}

/// now - ts in whole units, refusing a reading from the future (clock skew) or one older than max_age.
fn age(ts: i64, now: i64, max_age: u64, future: &'static str, stale: &'static str) -> Result<u64, FleetError> {
    if ts > now {
        return Err(FleetError::Invalid(future));
    }
    let a = (now as i128 - ts as i128) as u64;
    if a > max_age {
        return Err(FleetError::Stale(stale));
    }
    Ok(a)
}

// ------------------------------------------------------------------------------------------------ 1. ERC-4626 + Pendle + oracle lag
/// An OpenZeppelin ERC-4626 vault's state in the view `previewX` reads.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Erc4626Vault {
    pub total_assets: u128,
    pub total_supply: u128,
    /// `_decimalsOffset()`: virtual shares are 10^decimals_offset (0..=FK_ERC4626_MAX_DECIMALS_OFFSET).
    pub decimals_offset: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Erc4626Preview {
    /// previewDeposit(assets_in): shares minted, floor.
    pub preview_deposit: u128,
    /// previewMint(shares_in): assets required, ceil.
    pub preview_mint: u128,
    /// previewWithdraw(assets_in): shares burned, ceil.
    pub preview_withdraw: u128,
    /// previewRedeem(shares_in): assets returned, floor.
    pub preview_redeem: u128,
    /// previewRedeem(1e18 raw shares): raw assets per 1e18 raw shares, floor.
    pub assets_per_share_e18: u128,
}

/// OpenZeppelin ERC-4626 (v4.9 / v5) previews: `_convertToShares(a, r) = a.mulDiv(supply + 10^offset, assets + 1, r)` and
/// `_convertToAssets(s, r) = s.mulDiv(assets + 1, supply + 10^offset, r)`.
pub fn erc4626_preview(v: &Erc4626Vault, assets_in: u128, shares_in: u128) -> Result<Erc4626Preview, FleetError> {
    if v.decimals_offset > FK_ERC4626_MAX_DECIMALS_OFFSET {
        return Err(FleetError::Invalid("decimals_offset must be at most 18"));
    }
    let virtual_assets = v.total_assets.checked_add(1).ok_or(FleetError::Overflow)?;
    let virtual_supply =
        v.total_supply.checked_add(10u128.pow(v.decimals_offset)).ok_or(FleetError::Overflow)?;
    Ok(Erc4626Preview {
        preview_deposit: floor_md(assets_in, virtual_supply, virtual_assets)?,
        preview_mint: ceil_md(shares_in, virtual_assets, virtual_supply)?,
        preview_withdraw: ceil_md(assets_in, virtual_supply, virtual_assets)?,
        preview_redeem: floor_md(shares_in, virtual_assets, virtual_supply)?,
        assets_per_share_e18: floor_md(FK_E18, virtual_assets, virtual_supply)?,
    })
}

/// A Pendle principal token in its market's view.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PendlePt {
    /// PT price in SY (Pendle oracle `getPtToSyRate`), 1e18.
    pub pt_to_sy_rate_e18: u128,
    /// SY `exchangeRate()`: assets per SY, 1e18 (pass 1e18 when the PT rate is already in assets).
    pub sy_exchange_rate_e18: u128,
    pub expiry_ts: i64,
    pub now_ts: i64,
    /// Benchmark yield the PT's implied APR is spread against (underlying APY, funding, borrow rate), bps.
    pub reference_apr_bps: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PendleQuote {
    /// floor(pt_to_sy_rate_e18 * sy_exchange_rate_e18 / 1e18): PT price in assets.
    pub pt_to_asset_e18: u128,
    pub seconds_to_expiry: u64,
    /// 1e18 - pt_to_asset_e18 (negative when the PT trades above par).
    pub discount_to_par_e18: i128,
    /// discount_to_par_e18 in bps of par, rounded toward zero.
    pub discount_to_par_bps: i128,
    /// Simple (non-compounded) annualised yield to expiry: (par - p) / p * year / seconds_to_expiry in bps, toward zero.
    pub implied_apr_bps: i128,
    /// implied_apr_bps - reference_apr_bps.
    pub yield_spread_bps: i128,
}

pub fn pendle_pt_quote(p: &PendlePt) -> Result<PendleQuote, FleetError> {
    if p.pt_to_sy_rate_e18 == 0 {
        return Err(FleetError::Invalid("pt_to_sy_rate_e18 must be positive"));
    }
    if p.sy_exchange_rate_e18 == 0 {
        return Err(FleetError::Invalid("sy_exchange_rate_e18 must be positive"));
    }
    if p.now_ts >= p.expiry_ts {
        return Err(FleetError::Expired);
    }
    let tte = (p.expiry_ts as i128 - p.now_ts as i128) as u128;
    let x = floor_md(p.pt_to_sy_rate_e18, p.sy_exchange_rate_e18, FK_E18)?;
    if x == 0 {
        return Err(FleetError::Invalid("pt_to_asset rate floors to zero"));
    }
    if x > I128_MAX_U {
        return Err(FleetError::Overflow);
    }
    let (negative, mag) = if x <= FK_E18 { (false, FK_E18 - x) } else { (true, x - FK_E18) };
    let discount_to_par_e18 = signed(negative, mag)?;
    let discount_to_par_bps = signed(negative, mag / (FK_E18 / FK_BPS_DENOM))?;
    // floor(floor(mag * K / x) / tte) == floor(mag * K / (x * tte)) for positive integers.
    let apr_mag = floor_md(mag, FK_BPS_DENOM * FK_SECONDS_PER_YEAR, x)? / tte;
    let implied_apr_bps = signed(negative, apr_mag)?;
    let yield_spread_bps =
        implied_apr_bps.checked_sub(p.reference_apr_bps as i128).ok_or(FleetError::Overflow)?;
    Ok(PendleQuote {
        pt_to_asset_e18: x,
        seconds_to_expiry: tte as u64,
        discount_to_par_e18,
        discount_to_par_bps,
        implied_apr_bps,
        yield_spread_bps,
    })
}

/// A fast pull oracle (Pyth) against the slow push oracle (Chainlink) a protocol settles on, both normalised to 1e18.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OracleLag {
    pub fast_price_e18: u128,
    /// Pyth confidence interval (0 when the feed has none); must stay below fast_price_e18.
    pub fast_conf_e18: u128,
    pub fast_publish_ts: i64,
    pub slow_price_e18: u128,
    pub slow_updated_ts: i64,
    pub now_ts: i64,
    pub max_fast_age_secs: u64,
    /// Chainlink heartbeat plus grace: an answer older than this is a dead feed, not a lag.
    pub max_slow_age_secs: u64,
    /// Round-trip execution cost deducted from the edge, bps (<= 10_000).
    pub cost_bps: u32,
    pub min_edge_bps: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OracleLagEdge {
    /// floor(|fast - slow| * 1e4 / slow).
    pub gap_bps: u128,
    /// floor(max(|fast - slow| - conf, 0) * 1e4 / slow).
    pub conf_adjusted_gap_bps: u128,
    /// conf_adjusted_gap_bps - cost_bps.
    pub edge_bps: i128,
    /// +1 when fast > slow (the slow oracle should move up), -1 when below, 0 when equal.
    pub direction: i32,
    pub fast_age_secs: u64,
    pub slow_age_secs: u64,
    /// direction != 0 and edge_bps > 0 and edge_bps >= min_edge_bps, with both readings fresh.
    pub edge_ok: bool,
}

pub fn oracle_lag_edge(o: &OracleLag) -> Result<OracleLagEdge, FleetError> {
    if o.fast_price_e18 == 0 || o.slow_price_e18 == 0 {
        return Err(FleetError::Invalid("oracle prices must be positive"));
    }
    if o.fast_conf_e18 >= o.fast_price_e18 {
        return Err(FleetError::Invalid("fast_conf_e18 must be below fast_price_e18"));
    }
    if o.cost_bps as u128 > FK_BPS_DENOM {
        return Err(FleetError::Invalid("cost_bps must be at most 10000"));
    }
    if o.min_edge_bps as u128 > FK_BPS_DENOM {
        return Err(FleetError::Invalid("min_edge_bps must be at most 10000"));
    }
    let fast_age_secs = age(
        o.fast_publish_ts,
        o.now_ts,
        o.max_fast_age_secs,
        "fast_publish_ts is after now_ts (clock skew)",
        "fast oracle (Pyth) is older than max_fast_age_secs",
    )?;
    let slow_age_secs = age(
        o.slow_updated_ts,
        o.now_ts,
        o.max_slow_age_secs,
        "slow_updated_ts is after now_ts (clock skew)",
        "slow oracle (Chainlink) is older than max_slow_age_secs",
    )?;
    let (direction, gap) = match o.fast_price_e18.cmp(&o.slow_price_e18) {
        std::cmp::Ordering::Greater => (1, o.fast_price_e18 - o.slow_price_e18),
        std::cmp::Ordering::Less => (-1, o.slow_price_e18 - o.fast_price_e18),
        std::cmp::Ordering::Equal => (0, 0),
    };
    let gap_bps = floor_md(gap, FK_BPS_DENOM, o.slow_price_e18)?;
    let conf_adjusted_gap_bps = floor_md(gap.saturating_sub(o.fast_conf_e18), FK_BPS_DENOM, o.slow_price_e18)?;
    let edge_bps = pos_i128(conf_adjusted_gap_bps)? - o.cost_bps as i128;
    let edge_ok = direction != 0 && edge_bps > 0 && edge_bps >= o.min_edge_bps as i128;
    Ok(OracleLagEdge { gap_bps, conf_adjusted_gap_bps, edge_bps, direction, fast_age_secs, slow_age_secs, edge_ok })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Erc4626PendleQuote {
    pub vault: Erc4626Preview,
    pub pendle: Option<PendleQuote>,
    pub oracle: Option<OracleLagEdge>,
}

/// Kernel 14: the vault previews, plus the Pendle and oracle-lag sections when given. Any section's refusal refuses the call.
pub fn erc4626_pendle_quote(
    vault: &Erc4626Vault,
    assets_in: u128,
    shares_in: u128,
    pendle: Option<&PendlePt>,
    oracle: Option<&OracleLag>,
) -> Result<Erc4626PendleQuote, FleetError> {
    let preview = erc4626_preview(vault, assets_in, shares_in)?;
    let pendle = pendle.map(pendle_pt_quote).transpose()?;
    let oracle = oracle.map(oracle_lag_edge).transpose()?;
    Ok(Erc4626PendleQuote { vault: preview, pendle, oracle })
}

// ------------------------------------------------------------------------------------------------ 2. PGA Nash tip
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PgaTip {
    /// The priority tip to bid (0 whenever should_bid is false).
    pub tip_wei: u128,
    /// Expected net EV of the evaluated bid: floor(E * win) - tip; with gross <= base gas, -ceil((gas - gross) * p).
    pub net_ev_wei: i128,
    pub should_bid: bool,
    /// E = floor((gross - base gas) * inclusion_prob_bps / 1e4).
    pub prize_wei: u128,
    /// floor(E * (k - 1) / k^2): every rival's equilibrium tip.
    pub nash_tip_wei: u128,
    /// floor(gross * max_tip_share_bps / 1e4).
    pub tip_cap_wei: u128,
    /// floor(1e4 * tip / (tip + (k - 1) * nash_tip)) under the Tullock success function (1e4 / k when every tip is 0).
    pub win_prob_bps: u32,
    /// The cap bound the tip below the equilibrium.
    pub capped: bool,
}

/// Kernel 15: Priority Gas Auction tip as a Tullock lottery contest (win probability tip_i / sum of tips, all-pay tips).
pub fn pga_nash_tip_wei(
    gross_ev_wei: u128,
    base_gas_cost_wei: u128,
    competitor_count: u32,
    inclusion_prob_bps: u32,
    max_tip_share_bps: u32,
) -> Result<PgaTip, FleetError> {
    if gross_ev_wei > I128_MAX_U {
        return Err(FleetError::Invalid("gross_ev_wei must be at most 2^127 - 1"));
    }
    if base_gas_cost_wei > I128_MAX_U {
        return Err(FleetError::Invalid("base_gas_cost_wei must be at most 2^127 - 1"));
    }
    if competitor_count > FK_PGA_MAX_COMPETITORS {
        return Err(FleetError::Invalid("competitor_count must be at most 10000"));
    }
    if inclusion_prob_bps as u128 > FK_BPS_DENOM {
        return Err(FleetError::Invalid("inclusion_prob_bps must be at most 10000"));
    }
    if max_tip_share_bps as u128 > FK_BPS_DENOM {
        return Err(FleetError::Invalid("max_tip_share_bps must be at most 10000"));
    }
    let p = inclusion_prob_bps as u128;
    let tip_cap_wei = floor_md(gross_ev_wei, max_tip_share_bps as u128, FK_BPS_DENOM)?;
    if gross_ev_wei <= base_gas_cost_wei {
        let loss = ceil_md(base_gas_cost_wei - gross_ev_wei, p, FK_BPS_DENOM)?;
        return Ok(PgaTip {
            tip_wei: 0,
            net_ev_wei: neg_i128(loss)?,
            should_bid: false,
            prize_wei: 0,
            nash_tip_wei: 0,
            tip_cap_wei,
            win_prob_bps: 0,
            capped: false,
        });
    }
    let prize = floor_md(gross_ev_wei - base_gas_cost_wei, p, FK_BPS_DENOM)?;
    let k = competitor_count as u128 + 1;
    let nash = floor_md(prize, k - 1, k * k)?;
    let tip = nash.min(tip_cap_wei);
    let rivals = (k - 1).checked_mul(nash).ok_or(FleetError::Overflow)?;
    let den = tip.checked_add(rivals).ok_or(FleetError::Overflow)?;
    let (win_value, win_bps) = if den == 0 {
        (prize / k, FK_BPS_DENOM / k)
    } else {
        (floor_md(prize, tip, den)?, floor_md(FK_BPS_DENOM, tip, den)?)
    };
    let net_ev_wei = pos_i128(win_value)? - pos_i128(tip)?;
    let should_bid = net_ev_wei > 0;
    Ok(PgaTip {
        tip_wei: if should_bid { tip } else { 0 },
        net_ev_wei,
        should_bid,
        prize_wei: prize,
        nash_tip_wei: nash,
        tip_cap_wei,
        win_prob_bps: win_bps as u32,
        capped: tip < nash,
    })
}

// ------------------------------------------------------------------------------------------------ 3. HyperCore vs HyperEVM arb
/// One two-leg basis trade between HyperCore (perp or spot book) and a HyperEVM pool. Every price is USD (quote) per whole
/// base unit at 1e18 and every timestamp is milliseconds on ONE clock (the caller's receipt clock; never mix clocks).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HyperArbInput {
    /// Base size in whole units at 1e18.
    pub size_e18: u128,
    /// HyperCore executable price for this side (bid when selling there, ask when buying).
    pub core_px_e18: u128,
    /// HyperEVM pool executable price for this side (e.g. from mc_evm_v3_v4_quote, pool fee already inside).
    pub evm_px_e18: u128,
    /// true: buy on the HyperEVM pool and sell on HyperCore; false: buy on HyperCore and sell on the pool.
    pub buy_on_evm: bool,
    /// Taker fee per leg in ppm of notional (HyperCore 4.5 bps = 450), rounded up.
    pub core_fee_ppm: u32,
    pub evm_fee_ppm: u32,
    /// Adverse slippage applied to both legs (< 10_000).
    pub slippage_bps: u32,
    /// HyperEVM gas for the pool leg in wei of HYPE (gas_used * effective gas price).
    pub gas_cost_wei: u128,
    pub hype_px_e18: u128,
    pub min_profit_usd_e6: u128,
    pub now_ms: i64,
    pub core_quote_ms: i64,
    pub evm_quote_ms: i64,
    pub hype_px_ms: i64,
    pub max_quote_age_ms: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HyperArbQuote {
    /// ceil(buy leg price * (1e4 + slippage) / 1e4).
    pub buy_px_e18: u128,
    /// floor(sell leg price * (1e4 - slippage) / 1e4).
    pub sell_px_e18: u128,
    /// ceil(size * buy_px / 1e30).
    pub buy_notional_usd_e6: u128,
    /// floor(size * sell_px / 1e30).
    pub sell_notional_usd_e6: u128,
    /// ceil(buy notional * buy fee ppm / 1e6) + ceil(sell notional * sell fee ppm / 1e6).
    pub fees_usd_e6: u128,
    /// ceil(gas_cost_wei * hype_px_e18 / 1e30).
    pub gas_usd_e6: u128,
    /// sell notional - buy notional.
    pub gross_pnl_usd_e6: i128,
    /// gross - fees - gas.
    pub net_ev_usd_e6: i128,
    /// floor((sell leg price - buy leg price) * 1e4 / buy leg price), raw venue basis before slippage and costs.
    pub basis_bps: i128,
    /// floor(net_ev * 1e4 / buy notional).
    pub edge_bps: i128,
    /// net_ev > 0 and net_ev >= min_profit_usd_e6.
    pub profitable: bool,
}

/// Kernel 16: exact two-leg HyperCore vs HyperEVM basis pricer.
pub fn hypercore_evm_arb_quote(a: &HyperArbInput) -> Result<HyperArbQuote, FleetError> {
    if a.size_e18 == 0 {
        return Err(FleetError::Invalid("size_e18 must be positive"));
    }
    if a.core_px_e18 == 0 {
        return Err(FleetError::Invalid("core_px_e18 must be positive"));
    }
    if a.evm_px_e18 == 0 {
        return Err(FleetError::Invalid("evm_px_e18 must be positive"));
    }
    if a.hype_px_e18 == 0 {
        return Err(FleetError::Invalid("hype_px_e18 must be positive"));
    }
    if a.core_fee_ppm as u128 >= FK_PPM_DENOM || a.evm_fee_ppm as u128 >= FK_PPM_DENOM {
        return Err(FleetError::Invalid("fees must be below 1000000 ppm"));
    }
    if a.slippage_bps as u128 >= FK_BPS_DENOM {
        return Err(FleetError::Invalid("slippage_bps must be below 10000"));
    }
    if a.min_profit_usd_e6 > I128_MAX_U {
        return Err(FleetError::Invalid("min_profit_usd_e6 must be at most 2^127 - 1"));
    }
    age(
        a.core_quote_ms,
        a.now_ms,
        a.max_quote_age_ms,
        "core_quote_ms is after now_ms (clock skew)",
        "HyperCore quote is older than max_quote_age_ms",
    )?;
    age(
        a.evm_quote_ms,
        a.now_ms,
        a.max_quote_age_ms,
        "evm_quote_ms is after now_ms (clock skew)",
        "HyperEVM quote is older than max_quote_age_ms",
    )?;
    age(
        a.hype_px_ms,
        a.now_ms,
        a.max_quote_age_ms,
        "hype_px_ms is after now_ms (clock skew)",
        "HYPE price is older than max_quote_age_ms",
    )?;
    let (buy_raw, sell_raw, buy_fee_ppm, sell_fee_ppm) = if a.buy_on_evm {
        (a.evm_px_e18, a.core_px_e18, a.evm_fee_ppm, a.core_fee_ppm)
    } else {
        (a.core_px_e18, a.evm_px_e18, a.core_fee_ppm, a.evm_fee_ppm)
    };
    let slip = a.slippage_bps as u128;
    let buy_px_e18 = ceil_md(buy_raw, FK_BPS_DENOM + slip, FK_BPS_DENOM)?;
    let sell_px_e18 = floor_md(sell_raw, FK_BPS_DENOM - slip, FK_BPS_DENOM)?;
    let buy_notional_usd_e6 = ceil_md(a.size_e18, buy_px_e18, FK_NOTIONAL_DIVISOR)?;
    let sell_notional_usd_e6 = floor_md(a.size_e18, sell_px_e18, FK_NOTIONAL_DIVISOR)?;
    let buy_fee = ceil_md(buy_notional_usd_e6, buy_fee_ppm as u128, FK_PPM_DENOM)?;
    let sell_fee = ceil_md(sell_notional_usd_e6, sell_fee_ppm as u128, FK_PPM_DENOM)?;
    let fees_usd_e6 = buy_fee.checked_add(sell_fee).ok_or(FleetError::Overflow)?;
    let gas_usd_e6 = ceil_md(a.gas_cost_wei, a.hype_px_e18, FK_NOTIONAL_DIVISOR)?;
    let gross_pnl_usd_e6 = pos_i128(sell_notional_usd_e6)? - pos_i128(buy_notional_usd_e6)?;
    let costs = pos_i128(fees_usd_e6.checked_add(gas_usd_e6).ok_or(FleetError::Overflow)?)?;
    let net_ev_usd_e6 = gross_pnl_usd_e6.checked_sub(costs).ok_or(FleetError::Overflow)?;
    let basis_bps = if sell_raw >= buy_raw {
        pos_i128(floor_md(sell_raw - buy_raw, FK_BPS_DENOM, buy_raw)?)?
    } else {
        neg_i128(ceil_md(buy_raw - sell_raw, FK_BPS_DENOM, buy_raw)?)?
    };
    let edge_bps = signed_bps_floor(net_ev_usd_e6, buy_notional_usd_e6)?;
    let profitable = net_ev_usd_e6 > 0 && net_ev_usd_e6 >= a.min_profit_usd_e6 as i128;
    Ok(HyperArbQuote {
        buy_px_e18,
        sell_px_e18,
        buy_notional_usd_e6,
        sell_notional_usd_e6,
        fees_usd_e6,
        gas_usd_e6,
        gross_pnl_usd_e6,
        net_ev_usd_e6,
        basis_bps,
        edge_bps,
        profitable,
    })
}

/// Every rule and constant the Python and JS twins must share before dispatching to this build (isolated FK_* namespace).
pub fn contract() -> String {
    let fields: [(&str, i128); 9] = [
        ("FK_BPS_DENOM", FK_BPS_DENOM as i128),
        ("FK_PPM_DENOM", FK_PPM_DENOM as i128),
        ("FK_E18", FK_E18 as i128),
        ("FK_USD_E6", FK_USD_E6 as i128),
        ("FK_NOTIONAL_DIVISOR", FK_NOTIONAL_DIVISOR as i128),
        ("FK_SECONDS_PER_YEAR", FK_SECONDS_PER_YEAR as i128),
        ("FK_ERC4626_MAX_DECIMALS_OFFSET", FK_ERC4626_MAX_DECIMALS_OFFSET as i128),
        ("FK_PGA_MAX_COMPETITORS", FK_PGA_MAX_COMPETITORS as i128),
        ("FK_PGA_MODEL_TULLOCK", 1),
    ];
    let mut text = format!("fleet_kernels/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

/// Strict PyO3 boundary wrappers registered into `apex_core` by `register` (feature "python"). Integers refuse Python `bool`
/// and `numpy.bool_`; sections are exact tuples or lists of fixed length; a missing section is `None`.
#[cfg(feature = "python")]
pub mod pybind {
    use pyo3::exceptions::{PyTypeError, PyValueError};
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyList, PyTuple};

    use super::{Erc4626Vault, FleetError, HyperArbInput, OracleLag, PendlePt};

    type PendleOut = (u128, u64, i128, i128, i128, i128);
    type OracleOut = (u128, u128, i128, i32, u64, u64, bool);

    fn no_bool(value: &Bound<'_, PyAny>, what: &str) -> PyResult<()> {
        if value.is_instance_of::<PyBool>() || value.extract::<bool>().is_ok() {
            return Err(PyTypeError::new_err(format!("{what} must be an int, not a bool")));
        }
        Ok(())
    }

    fn flag(value: &Bound<'_, PyAny>, what: &str) -> PyResult<bool> {
        value.extract::<bool>().map_err(|_| PyTypeError::new_err(format!("{what} must be a bool")))
    }

    fn int_u32(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u32> {
        no_bool(value, what)?;
        value.extract::<u32>()
    }

    fn int_u64(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u64> {
        no_bool(value, what)?;
        value.extract::<u64>()
    }

    fn int_u128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u128> {
        no_bool(value, what)?;
        value.extract::<u128>()
    }

    fn int_i64(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i64> {
        no_bool(value, what)?;
        value.extract::<i64>()
    }

    fn fields<'py>(value: &Bound<'py, PyAny>, what: &str, n: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let v: Vec<Bound<'py, PyAny>> = if value.is_exact_instance_of::<PyTuple>() {
            value.cast::<PyTuple>()?.iter().collect()
        } else if value.is_exact_instance_of::<PyList>() {
            value.cast::<PyList>()?.iter().collect()
        } else {
            return Err(PyTypeError::new_err(format!("{what} must be an exact tuple or list")));
        };
        if v.len() != n {
            return Err(PyValueError::new_err(format!("{what} has {n} fields")));
        }
        Ok(v)
    }

    fn refusal(e: FleetError) -> PyErr {
        PyValueError::new_err(e.to_string())
    }

    /// vault (total_assets, total_supply, decimals_offset, assets_in, shares_in); pendle (pt_to_sy_rate_e18,
    /// sy_exchange_rate_e18, expiry_ts, now_ts, reference_apr_bps) or None; oracle (fast_price_e18, fast_conf_e18,
    /// fast_publish_ts, slow_price_e18, slow_updated_ts, now_ts, max_fast_age_secs, max_slow_age_secs, cost_bps,
    /// min_edge_bps) or None. Returns (deposit, mint, withdraw, redeem, assets_per_share_e18, pendle tuple | None,
    /// oracle tuple | None).
    #[pyfunction]
    #[allow(clippy::type_complexity)]
    pub fn mc_erc4626_pendle_quote(
        vault: &Bound<'_, PyAny>,
        pendle: &Bound<'_, PyAny>,
        oracle: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u128, u128, u128, Option<PendleOut>, Option<OracleOut>)> {
        let f = fields(vault, "an ERC-4626 vault", 5)?;
        let v = Erc4626Vault {
            total_assets: int_u128(&f[0], "total_assets")?,
            total_supply: int_u128(&f[1], "total_supply")?,
            decimals_offset: int_u32(&f[2], "decimals_offset")?,
        };
        let (assets_in, shares_in) = (int_u128(&f[3], "assets_in")?, int_u128(&f[4], "shares_in")?);
        let pendle = if pendle.is_none() {
            None
        } else {
            let p = fields(pendle, "a Pendle PT section", 5)?;
            Some(PendlePt {
                pt_to_sy_rate_e18: int_u128(&p[0], "pt_to_sy_rate_e18")?,
                sy_exchange_rate_e18: int_u128(&p[1], "sy_exchange_rate_e18")?,
                expiry_ts: int_i64(&p[2], "expiry_ts")?,
                now_ts: int_i64(&p[3], "now_ts")?,
                reference_apr_bps: int_i64(&p[4], "reference_apr_bps")?,
            })
        };
        let oracle = if oracle.is_none() {
            None
        } else {
            let o = fields(oracle, "an oracle-lag section", 10)?;
            Some(OracleLag {
                fast_price_e18: int_u128(&o[0], "fast_price_e18")?,
                fast_conf_e18: int_u128(&o[1], "fast_conf_e18")?,
                fast_publish_ts: int_i64(&o[2], "fast_publish_ts")?,
                slow_price_e18: int_u128(&o[3], "slow_price_e18")?,
                slow_updated_ts: int_i64(&o[4], "slow_updated_ts")?,
                now_ts: int_i64(&o[5], "now_ts")?,
                max_fast_age_secs: int_u64(&o[6], "max_fast_age_secs")?,
                max_slow_age_secs: int_u64(&o[7], "max_slow_age_secs")?,
                cost_bps: int_u32(&o[8], "cost_bps")?,
                min_edge_bps: int_u32(&o[9], "min_edge_bps")?,
            })
        };
        let q = super::erc4626_pendle_quote(&v, assets_in, shares_in, pendle.as_ref(), oracle.as_ref())
            .map_err(refusal)?;
        Ok((
            q.vault.preview_deposit,
            q.vault.preview_mint,
            q.vault.preview_withdraw,
            q.vault.preview_redeem,
            q.vault.assets_per_share_e18,
            q.pendle.map(|p| {
                (
                    p.pt_to_asset_e18,
                    p.seconds_to_expiry,
                    p.discount_to_par_e18,
                    p.discount_to_par_bps,
                    p.implied_apr_bps,
                    p.yield_spread_bps,
                )
            }),
            q.oracle.map(|o| {
                (
                    o.gap_bps,
                    o.conf_adjusted_gap_bps,
                    o.edge_bps,
                    o.direction,
                    o.fast_age_secs,
                    o.slow_age_secs,
                    o.edge_ok,
                )
            }),
        ))
    }

    /// (tip_wei, net_ev_wei, should_bid, prize_wei, nash_tip_wei, tip_cap_wei, win_prob_bps, capped).
    #[pyfunction]
    pub fn mc_pga_nash_tip_wei(
        gross_ev_wei: &Bound<'_, PyAny>,
        base_gas_cost_wei: &Bound<'_, PyAny>,
        competitor_count: &Bound<'_, PyAny>,
        inclusion_prob_bps: &Bound<'_, PyAny>,
        max_tip_share_bps: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, i128, bool, u128, u128, u128, u32, bool)> {
        let r = super::pga_nash_tip_wei(
            int_u128(gross_ev_wei, "gross_ev_wei")?,
            int_u128(base_gas_cost_wei, "base_gas_cost_wei")?,
            int_u32(competitor_count, "competitor_count")?,
            int_u32(inclusion_prob_bps, "inclusion_prob_bps")?,
            int_u32(max_tip_share_bps, "max_tip_share_bps")?,
        )
        .map_err(refusal)?;
        Ok((
            r.tip_wei,
            r.net_ev_wei,
            r.should_bid,
            r.prize_wei,
            r.nash_tip_wei,
            r.tip_cap_wei,
            r.win_prob_bps,
            r.capped,
        ))
    }

    /// arb (size_e18, core_px_e18, evm_px_e18, buy_on_evm, core_fee_ppm, evm_fee_ppm, slippage_bps, gas_cost_wei,
    /// hype_px_e18, min_profit_usd_e6, now_ms, core_quote_ms, evm_quote_ms, hype_px_ms, max_quote_age_ms). Returns
    /// (buy_px_e18, sell_px_e18, buy_notional_usd_e6, sell_notional_usd_e6, fees_usd_e6, gas_usd_e6, gross_pnl_usd_e6,
    /// net_ev_usd_e6, basis_bps, edge_bps, profitable).
    #[pyfunction]
    #[allow(clippy::type_complexity)]
    pub fn mc_hypercore_evm_arb_quote(
        arb: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u128, u128, u128, u128, i128, i128, i128, i128, bool)> {
        let f = fields(arb, "a HyperCore/HyperEVM arb", 15)?;
        let a = HyperArbInput {
            size_e18: int_u128(&f[0], "size_e18")?,
            core_px_e18: int_u128(&f[1], "core_px_e18")?,
            evm_px_e18: int_u128(&f[2], "evm_px_e18")?,
            buy_on_evm: flag(&f[3], "buy_on_evm")?,
            core_fee_ppm: int_u32(&f[4], "core_fee_ppm")?,
            evm_fee_ppm: int_u32(&f[5], "evm_fee_ppm")?,
            slippage_bps: int_u32(&f[6], "slippage_bps")?,
            gas_cost_wei: int_u128(&f[7], "gas_cost_wei")?,
            hype_px_e18: int_u128(&f[8], "hype_px_e18")?,
            min_profit_usd_e6: int_u128(&f[9], "min_profit_usd_e6")?,
            now_ms: int_i64(&f[10], "now_ms")?,
            core_quote_ms: int_i64(&f[11], "core_quote_ms")?,
            evm_quote_ms: int_i64(&f[12], "evm_quote_ms")?,
            hype_px_ms: int_i64(&f[13], "hype_px_ms")?,
            max_quote_age_ms: int_u64(&f[14], "max_quote_age_ms")?,
        };
        let q = super::hypercore_evm_arb_quote(&a).map_err(refusal)?;
        Ok((
            q.buy_px_e18,
            q.sell_px_e18,
            q.buy_notional_usd_e6,
            q.sell_notional_usd_e6,
            q.fees_usd_e6,
            q.gas_usd_e6,
            q.gross_pnl_usd_e6,
            q.net_ev_usd_e6,
            q.basis_bps,
            q.edge_bps,
            q.profitable,
        ))
    }

    #[pyfunction]
    pub fn fleet_kernels_contract() -> String {
        super::contract()
    }

    /// Called from py.rs's module initialiser.
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(mc_erc4626_pendle_quote, m)?)?;
        m.add_function(wrap_pyfunction!(mc_pga_nash_tip_wei, m)?)?;
        m.add_function(wrap_pyfunction!(mc_hypercore_evm_arb_quote, m)?)?;
        m.add_function(wrap_pyfunction!(fleet_kernels_contract, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    const E18: u128 = FK_E18;
    const U128_MAX: u128 = u128::MAX;

    fn vault(total_assets: u128, total_supply: u128, decimals_offset: u32) -> Erc4626Vault {
        Erc4626Vault { total_assets, total_supply, decimals_offset }
    }

    fn pendle(pt: u128, sy: u128, expiry: i64, now: i64, reference: i64) -> PendlePt {
        PendlePt { pt_to_sy_rate_e18: pt, sy_exchange_rate_e18: sy, expiry_ts: expiry, now_ts: now, reference_apr_bps: reference }
    }

    fn oracle(fast: u128, slow: u128) -> OracleLag {
        OracleLag {
            fast_price_e18: fast,
            fast_conf_e18: 0,
            fast_publish_ts: 1_700_000_000,
            slow_price_e18: slow,
            slow_updated_ts: 1_699_999_000,
            now_ts: 1_700_000_005,
            max_fast_age_secs: 10,
            max_slow_age_secs: 3_600,
            cost_bps: 10,
            min_edge_bps: 20,
        }
    }

    fn arb() -> HyperArbInput {
        HyperArbInput {
            size_e18: 1_000 * E18,
            core_px_e18: 25 * E18 + E18 / 10,
            evm_px_e18: 25 * E18,
            buy_on_evm: true,
            core_fee_ppm: 450,
            evm_fee_ppm: 0,
            slippage_bps: 5,
            gas_cost_wei: 300_000 * 2_000_000_000,
            hype_px_e18: 25 * E18,
            min_profit_usd_e6: 5 * FK_USD_E6,
            now_ms: 1_700_000_000_500,
            core_quote_ms: 1_700_000_000_400,
            evm_quote_ms: 1_700_000_000_300,
            hype_px_ms: 1_700_000_000_000,
            max_quote_age_ms: 1_000,
        }
    }

    // ------------------------------------------------------------------------------------------- ERC-4626
    #[test]
    fn erc4626_empty_vault_is_one_to_one_with_offset_zero() {
        let q = erc4626_preview(&vault(0, 0, 0), 1_000, 1_000).unwrap();
        assert_eq!((q.preview_deposit, q.preview_mint, q.preview_withdraw, q.preview_redeem), (1_000, 1_000, 1_000, 1_000));
        assert_eq!(q.assets_per_share_e18, E18);
    }

    #[test]
    fn erc4626_matches_openzeppelin_rounding_golden() {
        // totalAssets 1_000_000, totalSupply 999_000, offset 3: virtual supply 1_000_000, virtual assets 1_000_001.
        let v = vault(1_000_000, 999_000, 3);
        let q = erc4626_preview(&v, 12_345, 12_345).unwrap();
        // deposit floor(12345 * 1000000 / 1000001) = 12344 (12344.98...), withdraw ceil = 12345
        assert_eq!(q.preview_deposit, 12_344);
        assert_eq!(q.preview_withdraw, 12_345);
        // redeem floor(12345 * 1000001 / 1000000) = 12345, mint ceil = 12346 (12345.012...)
        assert_eq!(q.preview_redeem, 12_345);
        assert_eq!(q.preview_mint, 12_346);
        assert_eq!(q.assets_per_share_e18, 1_000_001_000_000_000_000);
    }

    #[test]
    fn erc4626_inflation_attack_dust_deposit_rounds_to_zero_shares() {
        // Donated vault: 1 share outstanding, 10^18 assets: a 10^17 deposit mints floor(1e17 * 2 / (1e18 + 1)) = 0 shares.
        let q = erc4626_preview(&vault(E18, 1, 0), E18 / 10, 0).unwrap();
        assert_eq!(q.preview_deposit, 0);
        assert_eq!(q.preview_withdraw, 1);
    }

    #[test]
    fn erc4626_refuses_bad_offset_and_overflow() {
        assert_eq!(
            erc4626_preview(&vault(1, 1, 19), 1, 1),
            Err(FleetError::Invalid("decimals_offset must be at most 18"))
        );
        assert_eq!(erc4626_preview(&vault(U128_MAX, 1, 0), 1, 1), Err(FleetError::Overflow));
        assert_eq!(erc4626_preview(&vault(1, U128_MAX, 0), 1, 1), Err(FleetError::Overflow));
        // shares_in * (assets + 1) / supply past u128
        assert_eq!(erc4626_preview(&vault(U128_MAX - 1, 0, 0), 0, U128_MAX), Err(FleetError::Overflow));
        // largest offset accepted
        assert!(erc4626_preview(&vault(0, 0, 18), 1, 1).is_ok());
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(512))]
        #[test]
        fn erc4626_rounding_directions_and_round_trips(
            ta in 0u128..(1u128 << 60), ts in 0u128..(1u128 << 60), off in 0u32..=18, amt in 0u128..(1u128 << 60),
        ) {
            let q = erc4626_preview(&vault(ta, ts, off), amt, amt).unwrap();
            prop_assert!(q.preview_deposit <= q.preview_withdraw);
            prop_assert!(q.preview_withdraw - q.preview_deposit <= 1);
            prop_assert!(q.preview_redeem <= q.preview_mint);
            prop_assert!(q.preview_mint - q.preview_redeem <= 1);
            // Round trip never creates value: redeem(deposit(a)) <= a and mint(withdraw-shares) >= a.
            let back = erc4626_preview(&vault(ta, ts, off), 0, q.preview_deposit).unwrap();
            prop_assert!(back.preview_redeem <= amt);
            let need = erc4626_preview(&vault(ta, ts, off), 0, q.preview_withdraw).unwrap();
            prop_assert!(need.preview_mint >= amt);
        }
    }

    // ------------------------------------------------------------------------------------------- Pendle
    #[test]
    fn pendle_golden_half_year_discount() {
        // PT 0.95 SY, SY = 1.0 asset, 182.5 days to expiry: discount 5 %, simple APR = 0.05/0.95 * 2 = 10.526 %.
        let q = pendle_pt_quote(&pendle(95 * E18 / 100, E18, 15_768_000, 0, 800)).unwrap();
        assert_eq!(q.pt_to_asset_e18, 95 * E18 / 100);
        assert_eq!(q.seconds_to_expiry, 15_768_000);
        assert_eq!(q.discount_to_par_e18, (5 * E18 / 100) as i128);
        assert_eq!(q.discount_to_par_bps, 500);
        assert_eq!(q.implied_apr_bps, 1_052);
        assert_eq!(q.yield_spread_bps, 252);
    }

    #[test]
    fn pendle_sy_index_scales_pt_and_above_par_is_negative() {
        // PT 0.9 SY with SY = 1.1 assets: PT = 0.99 assets.
        let q = pendle_pt_quote(&pendle(9 * E18 / 10, 11 * E18 / 10, 31_536_000, 0, 0)).unwrap();
        assert_eq!(q.pt_to_asset_e18, 99 * E18 / 100);
        assert_eq!(q.discount_to_par_bps, 100);
        assert_eq!(q.implied_apr_bps, 101); // 0.01 / 0.99 = 1.0101 %
        let above = pendle_pt_quote(&pendle(101 * E18 / 100, E18, 31_536_000, 0, -50)).unwrap();
        assert_eq!(above.discount_to_par_e18, -((E18 / 100) as i128));
        assert_eq!(above.discount_to_par_bps, -100);
        assert_eq!(above.implied_apr_bps, -99); // toward zero: -0.990099 %
        assert_eq!(above.yield_spread_bps, -49);
    }

    #[test]
    fn pendle_refuses_expired_zero_and_overflow() {
        assert_eq!(pendle_pt_quote(&pendle(E18, E18, 100, 100, 0)), Err(FleetError::Expired));
        assert_eq!(pendle_pt_quote(&pendle(E18, E18, 100, 101, 0)), Err(FleetError::Expired));
        assert!(matches!(pendle_pt_quote(&pendle(0, E18, 100, 0, 0)), Err(FleetError::Invalid(_))));
        assert!(matches!(pendle_pt_quote(&pendle(E18, 0, 100, 0, 0)), Err(FleetError::Invalid(_))));
        assert_eq!(
            pendle_pt_quote(&pendle(1, 1, 100, 0, 0)),
            Err(FleetError::Invalid("pt_to_asset rate floors to zero"))
        );
        assert_eq!(pendle_pt_quote(&pendle(U128_MAX, U128_MAX, 100, 0, 0)), Err(FleetError::Overflow));
        // dust PT price (1 wei of asset) one second from expiry: the largest APR below par is exact, never wrapped
        assert_eq!(
            pendle_pt_quote(&pendle(1, E18, 1, 0, 0)).map(|q| q.implied_apr_bps),
            Ok(315_359_999_999_999_999_684_640_000_000)
        );
        // far above par the APR magnitude stays below 1e4 * year (mag < x)
        let far = pendle_pt_quote(&pendle(E18 * 1_000_000_000_000, E18, 1, 0, 0)).unwrap();
        assert_eq!(far.implied_apr_bps, -315_359_999_999);
        // the largest signed PT rate is accepted, one past it is refused
        assert!(pendle_pt_quote(&pendle(I128_MAX_U, E18, 1, 0, 0)).is_ok());
        assert_eq!(pendle_pt_quote(&pendle(I128_MAX_U + 1, E18, 1, 0, 0)), Err(FleetError::Overflow));
        // extreme clock span: i64::MIN now to i64::MAX expiry fits u64 exactly
        let q = pendle_pt_quote(&pendle(E18 / 2, E18, i64::MAX, i64::MIN, 0)).unwrap();
        assert_eq!(q.seconds_to_expiry, u64::MAX);
        assert_eq!(q.implied_apr_bps, 0);
    }

    // ------------------------------------------------------------------------------------------- oracle lag
    #[test]
    fn oracle_lag_golden_edge_and_direction() {
        // Pyth 2_010, Chainlink 2_000: gap 50 bps, minus 10 bps cost = 40 >= 20.
        let e = oracle_lag_edge(&oracle(2_010 * E18, 2_000 * E18)).unwrap();
        assert_eq!((e.gap_bps, e.conf_adjusted_gap_bps, e.edge_bps, e.direction), (50, 50, 40, 1));
        assert_eq!((e.fast_age_secs, e.slow_age_secs, e.edge_ok), (5, 1_005, true));
        let mut o = oracle(1_990 * E18, 2_000 * E18);
        o.fast_conf_e18 = 4 * E18; // 10 - 4 = 6 -> 30 bps, -10 cost = 20 >= 20
        let e = oracle_lag_edge(&o).unwrap();
        assert_eq!((e.gap_bps, e.conf_adjusted_gap_bps, e.edge_bps, e.direction, e.edge_ok), (50, 30, 20, -1, true));
        o.min_edge_bps = 21;
        assert!(!oracle_lag_edge(&o).unwrap().edge_ok);
        let flat = oracle_lag_edge(&oracle(2_000 * E18, 2_000 * E18)).unwrap();
        assert_eq!((flat.direction, flat.edge_bps, flat.edge_ok), (0, -10, false));
    }

    #[test]
    fn oracle_lag_fails_closed_on_stale_skew_and_bad_inputs() {
        let mut o = oracle(2_010 * E18, 2_000 * E18);
        o.now_ts = o.fast_publish_ts + 11;
        assert!(matches!(oracle_lag_edge(&o), Err(FleetError::Stale(_))));
        let mut o = oracle(2_010 * E18, 2_000 * E18);
        o.slow_updated_ts = o.now_ts - 3_601;
        assert!(matches!(oracle_lag_edge(&o), Err(FleetError::Stale(_))));
        let mut o = oracle(2_010 * E18, 2_000 * E18);
        o.fast_publish_ts = o.now_ts + 1;
        assert!(matches!(oracle_lag_edge(&o), Err(FleetError::Invalid(_))));
        assert!(matches!(oracle_lag_edge(&oracle(0, E18)), Err(FleetError::Invalid(_))));
        assert!(matches!(oracle_lag_edge(&oracle(E18, 0)), Err(FleetError::Invalid(_))));
        let mut o = oracle(E18, E18);
        o.fast_conf_e18 = E18;
        assert!(matches!(oracle_lag_edge(&o), Err(FleetError::Invalid(_))));
        let mut o = oracle(E18, E18);
        o.cost_bps = 10_001;
        assert!(matches!(oracle_lag_edge(&o), Err(FleetError::Invalid(_))));
        // A gap past u128 bps is refused, never wrapped; one past i128 bps likewise.
        assert_eq!(oracle_lag_edge(&oracle(U128_MAX, 1)), Err(FleetError::Overflow));
        assert_eq!(oracle_lag_edge(&oracle(I128_MAX_U / 9_999, 1)), Err(FleetError::Overflow));
    }

    #[test]
    fn combined_kernel_refuses_when_any_section_refuses() {
        let v = vault(1_000, 1_000, 0);
        let ok = erc4626_pendle_quote(&v, 10, 10, None, None).unwrap();
        assert!(ok.pendle.is_none() && ok.oracle.is_none());
        let p = pendle(E18, E18, 10, 10, 0);
        assert_eq!(erc4626_pendle_quote(&v, 10, 10, Some(&p), None), Err(FleetError::Expired));
        let full = erc4626_pendle_quote(
            &v,
            10,
            10,
            Some(&pendle(95 * E18 / 100, E18, 15_768_000, 0, 0)),
            Some(&oracle(2_010 * E18, 2_000 * E18)),
        )
        .unwrap();
        assert_eq!(full.pendle.unwrap().implied_apr_bps, 1_052);
        assert!(full.oracle.unwrap().edge_ok);
    }

    // ------------------------------------------------------------------------------------------- PGA
    #[test]
    fn pga_golden_tullock_equilibrium() {
        // gross 1 ETH, gas 0.01 ETH, 3 rivals (k = 4), inclusion 100 %, cap 90 %.
        let r = pga_nash_tip_wei(E18, E18 / 100, 3, 10_000, 9_000).unwrap();
        let prize = 99 * E18 / 100;
        assert_eq!(r.prize_wei, prize);
        assert_eq!(r.nash_tip_wei, prize * 3 / 16);
        assert_eq!(r.tip_wei, prize * 3 / 16);
        assert_eq!(r.win_prob_bps, 2_500);
        assert_eq!(r.net_ev_wei, (prize / 4 - prize * 3 / 16) as i128); // = prize / 16
        assert!(r.should_bid && !r.capped);
        assert_eq!(r.tip_cap_wei, 9 * E18 / 10);
    }

    #[test]
    fn pga_no_rivals_bids_zero_tip_and_keeps_prize() {
        let r = pga_nash_tip_wei(1_000_000, 100_000, 0, 5_000, 5_000).unwrap();
        assert_eq!((r.tip_wei, r.prize_wei, r.nash_tip_wei, r.win_prob_bps), (0, 450_000, 0, 10_000));
        assert_eq!(r.net_ev_wei, 450_000);
        assert!(r.should_bid);
    }

    #[test]
    fn pga_cap_binds_and_lowers_win_probability() {
        // k = 2: nash = prize / 4; cap 1 % of gross is far below it.
        let r = pga_nash_tip_wei(1_000_000_000, 0, 1, 10_000, 100).unwrap();
        assert_eq!((r.prize_wei, r.nash_tip_wei, r.tip_cap_wei), (1_000_000_000, 250_000_000, 10_000_000));
        assert!(r.capped);
        assert_eq!(r.tip_wei, 10_000_000);
        // win = 1e7 / (1e7 + 2.5e8) = 384 bps; value floor(1e9 * 1e7 / 2.6e8) = 38_461_538
        assert_eq!(r.win_prob_bps, 384);
        assert_eq!(r.net_ev_wei, 38_461_538 - 10_000_000);
        // a zero cap with live rivals: no tip, no win, no bid
        let z = pga_nash_tip_wei(1_000_000_000, 0, 1, 10_000, 0).unwrap();
        assert_eq!((z.tip_wei, z.net_ev_wei, z.should_bid, z.win_prob_bps), (0, 0, false, 0));
    }

    #[test]
    fn pga_fails_closed_on_zero_and_negative_ev() {
        let r = pga_nash_tip_wei(100, 100, 5, 10_000, 9_000).unwrap();
        assert_eq!((r.tip_wei, r.net_ev_wei, r.should_bid), (0, 0, false));
        let r = pga_nash_tip_wei(100, 1_000, 5, 5_000, 9_000).unwrap();
        assert_eq!((r.tip_wei, r.net_ev_wei, r.should_bid), (0, -450, false));
        let r = pga_nash_tip_wei(100, 1_001, 5, 5_000, 9_000).unwrap();
        assert_eq!(r.net_ev_wei, -451); // ceil(901 * 0.5): EV rounds down
        let r = pga_nash_tip_wei(E18, 0, 5, 0, 9_000).unwrap();
        assert_eq!((r.tip_wei, r.prize_wei, r.should_bid), (0, 0, false));
        let r = pga_nash_tip_wei(0, 0, 0, 10_000, 10_000).unwrap();
        assert_eq!((r.tip_wei, r.net_ev_wei, r.should_bid), (0, 0, false));
    }

    #[test]
    fn pga_refuses_out_of_range_inputs() {
        let big = I128_MAX_U + 1;
        assert!(matches!(pga_nash_tip_wei(big, 0, 1, 1, 1), Err(FleetError::Invalid(_))));
        assert!(matches!(pga_nash_tip_wei(1, big, 1, 1, 1), Err(FleetError::Invalid(_))));
        assert!(matches!(pga_nash_tip_wei(1, 0, 10_001, 1, 1), Err(FleetError::Invalid(_))));
        assert!(matches!(pga_nash_tip_wei(1, 0, 1, 10_001, 1), Err(FleetError::Invalid(_))));
        assert!(matches!(pga_nash_tip_wei(1, 0, 1, 1, 10_001), Err(FleetError::Invalid(_))));
        // the largest accepted values never overflow
        let r = pga_nash_tip_wei(I128_MAX_U, 0, FK_PGA_MAX_COMPETITORS, 10_000, 10_000).unwrap();
        assert!(r.should_bid && r.net_ev_wei > 0);
        let r = pga_nash_tip_wei(0, I128_MAX_U, FK_PGA_MAX_COMPETITORS, 10_000, 10_000).unwrap();
        assert_eq!(r.net_ev_wei, -i128::MAX);
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(1024))]
        #[test]
        fn pga_invariants(
            gross in 0u128..=I128_MAX_U, gas in 0u128..=I128_MAX_U, n in 0u32..=FK_PGA_MAX_COMPETITORS,
            p in 0u32..=10_000, share in 0u32..=10_000,
        ) {
            let r = pga_nash_tip_wei(gross, gas, n, p, share).unwrap();
            prop_assert!(r.tip_wei <= r.tip_cap_wei);
            prop_assert!(r.tip_wei <= r.nash_tip_wei);
            prop_assert!(r.prize_wei <= gross.saturating_sub(gas));
            prop_assert!(r.win_prob_bps <= 10_000);
            prop_assert_eq!(r.should_bid, r.net_ev_wei > 0);
            if !r.should_bid {
                prop_assert_eq!(r.tip_wei, 0);
            }
            // never bid into a non-positive surplus
            if gross <= gas {
                prop_assert!(!r.should_bid);
            }
            // tipping never costs more than the prize it chases
            prop_assert!(r.net_ev_wei <= r.prize_wei as i128);
        }
    }

    // ------------------------------------------------------------------------------------------- HyperCore vs HyperEVM
    #[test]
    fn arb_golden_buy_evm_sell_core() {
        let q = hypercore_evm_arb_quote(&arb()).unwrap();
        // buy 25.0 * 1.0005 = 25.0125 ; sell 25.1 * 0.9995 = 25.08745
        assert_eq!(q.buy_px_e18, 25_012_500_000_000_000_000);
        assert_eq!(q.sell_px_e18, 25_087_450_000_000_000_000);
        assert_eq!(q.buy_notional_usd_e6, 25_012_500_000);
        assert_eq!(q.sell_notional_usd_e6, 25_087_450_000);
        // sell leg on HyperCore at 450 ppm: ceil(25_087_450_000 * 450 / 1e6) = 11_289_353 (11_289_352.5)
        assert_eq!(q.fees_usd_e6, 11_289_353);
        // gas 6e14 wei * $25 = $0.015
        assert_eq!(q.gas_usd_e6, 15_000);
        assert_eq!(q.gross_pnl_usd_e6, 74_950_000);
        assert_eq!(q.net_ev_usd_e6, 74_950_000 - 11_289_353 - 15_000);
        assert_eq!(q.basis_bps, 40); // (25.1 - 25) / 25 = 40 bps
        assert_eq!(q.edge_bps, 25); // 63_645_647 * 1e4 / 25_012_500_000 = 25.44
        assert!(q.profitable);
    }

    #[test]
    fn arb_reverse_direction_is_unprofitable_and_edges_floor_negative() {
        let mut a = arb();
        a.buy_on_evm = false;
        let q = hypercore_evm_arb_quote(&a).unwrap();
        assert_eq!(q.basis_bps, -40); // floor((25 - 25.1) / 25.1 * 1e4) = floor(-39.84)
        assert!(q.net_ev_usd_e6 < 0);
        assert!(q.edge_bps < 0);
        assert!(!q.profitable);
        let exact = signed_bps_floor(-1, 3).unwrap();
        assert_eq!(exact, -3_334);
    }

    #[test]
    fn arb_min_profit_floor_gates_profitable() {
        let mut a = arb();
        a.min_profit_usd_e6 = 63_645_647;
        assert!(hypercore_evm_arb_quote(&a).unwrap().profitable);
        a.min_profit_usd_e6 = 63_645_648;
        assert!(!hypercore_evm_arb_quote(&a).unwrap().profitable);
    }

    #[test]
    fn arb_fails_closed_on_zero_stale_skew_and_overflow() {
        let invalid: [fn(&mut HyperArbInput); 9] = [
            |a: &mut HyperArbInput| a.size_e18 = 0,
            |a: &mut HyperArbInput| a.core_px_e18 = 0,
            |a: &mut HyperArbInput| a.evm_px_e18 = 0,
            |a: &mut HyperArbInput| a.hype_px_e18 = 0,
            |a: &mut HyperArbInput| a.core_fee_ppm = 1_000_000,
            |a: &mut HyperArbInput| a.evm_fee_ppm = 1_000_000,
            |a: &mut HyperArbInput| a.slippage_bps = 10_000,
            |a: &mut HyperArbInput| a.min_profit_usd_e6 = I128_MAX_U + 1,
            |a: &mut HyperArbInput| a.core_quote_ms = a.now_ms + 1,
        ];
        for f in invalid {
            let mut a = arb();
            f(&mut a);
            assert!(matches!(hypercore_evm_arb_quote(&a), Err(FleetError::Invalid(_))), "{a:?}");
        }
        let stale: [fn(&mut HyperArbInput); 3] = [
            |a: &mut HyperArbInput| a.core_quote_ms = a.now_ms - 1_001,
            |a: &mut HyperArbInput| a.evm_quote_ms = a.now_ms - 1_001,
            |a: &mut HyperArbInput| a.hype_px_ms = a.now_ms - 1_001,
        ];
        for f in stale {
            let mut a = arb();
            f(&mut a);
            assert!(matches!(hypercore_evm_arb_quote(&a), Err(FleetError::Stale(_))), "{a:?}");
        }
        let mut a = arb();
        a.size_e18 = U128_MAX;
        a.evm_px_e18 = U128_MAX / 2;
        assert_eq!(hypercore_evm_arb_quote(&a), Err(FleetError::Overflow));
        // exactly at the age limit is still fresh
        let mut a = arb();
        a.hype_px_ms = a.now_ms - 1_000;
        assert!(hypercore_evm_arb_quote(&a).is_ok());
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(1024))]
        #[test]
        fn arb_invariants(
            size in 1u128..(1u128 << 96), core in 1u128..(1u128 << 96), evm in 1u128..(1u128 << 96),
            buy_on_evm in any::<bool>(), cf in 0u32..1_000_000, ef in 0u32..1_000_000, slip in 0u32..10_000,
            gas in 0u128..(1u128 << 80), hype in 1u128..(1u128 << 80),
        ) {
            let mut a = arb();
            a.size_e18 = size;
            a.core_px_e18 = core;
            a.evm_px_e18 = evm;
            a.buy_on_evm = buy_on_evm;
            a.core_fee_ppm = cf;
            a.evm_fee_ppm = ef;
            a.slippage_bps = slip;
            a.gas_cost_wei = gas;
            a.hype_px_e18 = hype;
            let q = hypercore_evm_arb_quote(&a).unwrap();
            let (buy_raw, sell_raw) = if buy_on_evm { (evm, core) } else { (core, evm) };
            prop_assert!(q.buy_px_e18 >= buy_raw);
            prop_assert!(q.sell_px_e18 <= sell_raw);
            prop_assert!(q.buy_notional_usd_e6 >= 1);
            prop_assert!(q.net_ev_usd_e6 <= q.gross_pnl_usd_e6);
            prop_assert_eq!(q.gross_pnl_usd_e6 - q.net_ev_usd_e6, (q.fees_usd_e6 + q.gas_usd_e6) as i128);
            prop_assert!(!q.profitable || q.net_ev_usd_e6 > 0);
            // a non-positive basis can never be profitable once slippage and costs are paid
            if sell_raw <= buy_raw {
                prop_assert!(!q.profitable);
                prop_assert!(q.basis_bps <= 0);
            }
        }
    }

    // ------------------------------------------------------------------------------------------- contract
    #[test]
    fn contract_text_carries_every_rule() {
        assert_eq!(
            contract(),
            "fleet_kernels/1;FK_BPS_DENOM=10000;FK_PPM_DENOM=1000000;FK_E18=1000000000000000000;FK_USD_E6=1000000;\
             FK_NOTIONAL_DIVISOR=1000000000000000000000000000000;FK_SECONDS_PER_YEAR=31536000;\
             FK_ERC4626_MAX_DECIMALS_OFFSET=18;FK_PGA_MAX_COMPETITORS=10000;FK_PGA_MODEL_TULLOCK=1"
        );
    }
}
