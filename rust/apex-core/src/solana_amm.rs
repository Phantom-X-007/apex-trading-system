//! Solana AMM kernels (Wave 27): exact integer quotes on the three pool shapes an on-chain cycle crosses, a fee-adjusted cycle
//! prescreen, and the flash borrow that maximises a cycle's net.
//!
//!   clmm_quote            concentrated liquidity (Orca Whirlpool, Raydium CLMM): Q64.64 sqrt prices, crossing initialised ticks
//!   dlmm_quote            Meteora DLMM: discrete bins in the swap's direction, base + volatility fee pinned to a given clock
//!   cpmm_quote            constant product (Raydium AMM v4 / CPMM, PumpSwap): x*y = k, the fee on the input or the output
//!   cycle_fee_prescreen   does a 2-4 hop cycle's spot product, after every hop's fee, beat one? (Q64, rounded down)
//!   optimal_cycle_borrow  the borrow that maximises out - borrow - flash_fee(borrow): a closed form for two constant-product
//!                         hops, and a golden-section search on the exact integer profit for any 2-4 hop mix
//!   flash_fee             Kamino's flash-loan fee: ceil(borrow * num / den) plus a referral share, ceil(fee * bps / 10^4)
//!
//! Integers only: u64 token amounts, u128 prices and liquidity (Q64.64 where a price), i128 liquidity deltas, and a 256-bit
//! intermediate written out below. No f32, no f64. Outputs round down; required inputs and every fee (pool, Token-2022, flash)
//! round up, so a quote never promises more than the pool pays. A Token-2022 transfer fee (basis points, capped at the mint's
//! maximum) comes off the input before the pool sees it and off the output after it leaves.
//!
//! Every kernel fails closed: a parameter out of range, ticks or bins out of order, zero liquidity where input remains, a crossing
//! that drives liquidity out of range, a clock before the pool's last update, or an overflow is a refusal, never a best guess.
//!
//! The swap rules are written from the venues' public specifications (the CLMM swap step, Meteora's bin swap and fee rules,
//! Token-2022's fee); no venue SDK code is copied. Tick and bin prices are inputs (read from the chain), not recomputed here, so a
//! quote cannot disagree with the venue about them. A CLMM quote trusts the caller to list every initialised tick between the
//! current price and the limit; a DLMM quote treats a bin it is not given as empty.
//!
//! apex/core_bridge.py carries a bit-for-bit Python twin of each kernel (plain int) and runs it whenever this build is missing, is
//! switched off, or carries different rules (`contract()`); tests/test_wave27_rust_solana_amm.py holds both to the same vectors.
//! Nothing here sends a transaction, holds a key or opens a connection: it computes numbers, and the desk decides.

use std::cmp::Ordering;
use std::fmt;

/// Bumped whenever any rule below changes. The Python twin carries the same number, and the bridge hands a call to this build only
/// when the whole `contract()` text matches (see apex/core_bridge.py).
pub const CONTRACT_VERSION: u32 = 1;

/// Q64.64 fixed point: a price p is held as p * 2^64.
pub const Q64_SHIFT: u32 = 64;
/// The CLMM sqrt-price range (Raydium CLMM's bounds, which contain Orca Whirlpool's). Both are below 2^96, which the 256-bit
/// arithmetic below relies on.
pub const MIN_SQRT_PRICE_X64: u128 = 4_295_048_016;
pub const MAX_SQRT_PRICE_X64: u128 = 79_226_673_521_066_979_257_578_248_091;
/// CLMM fee rates are parts per million.
pub const CLMM_FEE_DENOM: u32 = 1_000_000;
/// Meteora DLMM fee rates are parts per 10^9, capped at 10 %.
pub const DLMM_FEE_PRECISION: u128 = 1_000_000_000;
pub const DLMM_MAX_FEE_RATE: u128 = 100_000_000;
pub const DLMM_BASIS_POINT_MAX: u128 = 10_000;
/// Meteora's variable fee is ceil(control * (volatility_accumulator * bin_step)^2 / this).
pub const DLMM_VARIABLE_FEE_SCALE: u128 = 100_000_000_000;
pub const DLMM_MAX_BASE_FEE_POWER: u8 = 9;
/// Token-2022's transfer fee is ceil(amount * bps / this), capped at the mint's maximum.
pub const TRANSFER_FEE_BPS_DENOM: u32 = 10_000;
/// A flash lender's referral share is ceil(protocol_fee * bps / this) on top of its fee (Kamino's rule).
pub const FLASH_REFERRAL_BPS_DENOM: u32 = 10_000;
/// Most initialised ticks, or bins, one quote takes.
pub const MAX_TICKS: usize = 1_024;
pub const MAX_BINS: usize = 1_024;
/// A cycle has two to four hops.
pub const MIN_HOPS: usize = 2;
pub const MAX_HOPS: usize = 4;
/// 1/phi to twelve digits: the golden-section probe step is floor(width * GOLDEN_NUM / GOLDEN_DEN).
pub const GOLDEN_NUM: u128 = 618_033_988_749;
pub const GOLDEN_DEN: u128 = 1_000_000_000_000;
/// At or below this width the search stops narrowing and tries every borrow that is left.
pub const SEARCH_BRUTE_WIDTH: u64 = 4;
/// Fixed-point bits of the closed-form borrow's virtual reserves.
pub const CLOSED_FORM_Q: u32 = 32;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AmmError {
    /// A parameter the kernel will not take: out of range, out of order, or a fee of 100 % or more.
    Invalid(&'static str),
    /// A value that does not fit its type (a step paying out more than a u64, a product beyond u128).
    Overflow,
    /// Input remains where the pool holds no liquidity.
    ZeroLiquidity,
    /// Crossing a tick would drive the pool's liquidity below zero or past u128: the tick data is inconsistent.
    LiquidityOutOfRange,
    /// Every borrow in the range was refused or could not be filled in full.
    NoFeasibleBorrow,
    /// An invariant the math proves broke. Never expected; a refusal all the same.
    Internal,
}

impl fmt::Display for AmmError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AmmError::Invalid(what) => write!(f, "{what}"),
            AmmError::Overflow => write!(f, "overflow: a value does not fit its integer type"),
            AmmError::ZeroLiquidity => write!(f, "zero liquidity where input remains"),
            AmmError::LiquidityOutOfRange => write!(f, "crossing a tick drives liquidity out of range"),
            AmmError::NoFeasibleBorrow => write!(f, "no borrow in the range can be filled in full"),
            AmmError::Internal => write!(f, "internal: a proved invariant failed"),
        }
    }
}

impl std::error::Error for AmmError {}

// ------------------------------------------------------------------------------------------------ 256-bit arithmetic
const LO64: u128 = u64::MAX as u128;

/// An unsigned 256-bit integer, hi * 2^128 + lo. Field order makes the derived ordering numeric.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct U256 {
    hi: u128,
    lo: u128,
}

impl U256 {
    const ZERO: U256 = U256 { hi: 0, lo: 0 };
    const ONE: U256 = U256 { hi: 0, lo: 1 };

    fn from_u128(v: u128) -> U256 {
        U256 { hi: 0, lo: v }
    }

    /// v * 2^64, exactly.
    fn shl64(v: u128) -> U256 {
        U256 { hi: v >> 64, lo: v << 64 }
    }

    /// a * b, exactly.
    fn mul(a: u128, b: u128) -> U256 {
        let (a1, a0, b1, b0) = (a >> 64, a & LO64, b >> 64, b & LO64);
        let (p00, p01, p10, p11) = (a0 * b0, a0 * b1, a1 * b0, a1 * b1);
        let mid = (p00 >> 64) + (p01 & LO64) + (p10 & LO64);
        U256 { hi: p11 + (p01 >> 64) + (p10 >> 64) + (mid >> 64), lo: (p00 & LO64) | (mid << 64) }
    }

    fn to_u128(self) -> Option<u128> {
        (self.hi == 0).then_some(self.lo)
    }

    fn bits(self) -> u32 {
        if self.hi != 0 {
            256 - self.hi.leading_zeros()
        } else {
            128 - self.lo.leading_zeros()
        }
    }

    fn checked_add(self, o: U256) -> Option<U256> {
        let (lo, carry) = self.lo.overflowing_add(o.lo);
        Some(U256 { hi: self.hi.checked_add(o.hi)?.checked_add(carry as u128)?, lo })
    }

    fn checked_sub(self, o: U256) -> Option<U256> {
        if self < o {
            return None;
        }
        let (lo, borrow) = self.lo.overflowing_sub(o.lo);
        Some(U256 { hi: self.hi - o.hi - borrow as u128, lo })
    }

    fn checked_mul_u128(self, m: u128) -> Option<U256> {
        let (lo, hi) = (U256::mul(self.lo, m), U256::mul(self.hi, m));
        if hi.hi != 0 {
            return None;
        }
        lo.checked_add(U256 { hi: hi.lo, lo: 0 })
    }

    fn shr(self, k: u32) -> U256 {
        match k {
            0 => self,
            1..=127 => U256 { hi: self.hi >> k, lo: (self.lo >> k) | (self.hi << (128 - k)) },
            128..=255 => U256 { hi: 0, lo: self.hi >> (k - 128) },
            _ => U256::ZERO,
        }
    }

    /// self * 2^k, or None if a bit would be lost.
    fn checked_shl(self, k: u32) -> Option<U256> {
        if self == U256::ZERO {
            return Some(self);
        }
        if self.bits() + k > 256 {
            return None;
        }
        Some(match k {
            0 => self,
            1..=127 => U256 { hi: (self.hi << k) | (self.lo >> (128 - k)), lo: self.lo << k },
            _ => U256 { hi: self.lo << (k - 128), lo: 0 },
        })
    }
}

/// (u1 * 2^128 + u0) / v and its remainder, for u1 < v (so the quotient fits a u128): long division in 64-bit half words,
/// normalised so that each quotient digit's estimate is off by at most two (Knuth's algorithm D, as Hacker's Delight `divlu`).
fn div_wide(u1: u128, u0: u128, v: u128) -> (u128, u128) {
    debug_assert!(v != 0 && u1 < v);
    const B: u128 = 1 << 64;
    let s = v.leading_zeros();
    let v = v << s;
    let (vn1, vn0) = (v >> 64, v & LO64);
    let un32 = if s == 0 { u1 } else { (u1 << s) | (u0 >> (128 - s)) };
    let un10 = u0 << s;
    let (un1, un0) = (un10 >> 64, un10 & LO64);
    let mut q1 = un32 / vn1;
    let mut rhat = un32 - q1 * vn1;
    while q1 >= B || q1 * vn0 > (rhat << 64) + un1 {
        q1 -= 1;
        rhat += vn1;
        if rhat >= B {
            break;
        }
    }
    let un21 = (un32 << 64).wrapping_add(un1).wrapping_sub(q1.wrapping_mul(v));
    let mut q0 = un21 / vn1;
    let mut rhat = un21 - q0 * vn1;
    while q0 >= B || q0 * vn0 > (rhat << 64) + un0 {
        q0 -= 1;
        rhat += vn1;
        if rhat >= B {
            break;
        }
    }
    let r = (un21 << 64).wrapping_add(un0).wrapping_sub(q0.wrapping_mul(v)) >> s;
    ((q1 << 64) | q0, r)
}

/// n / d and n % d, exactly; None when d is zero.
fn div_rem(n: U256, d: U256) -> Option<(U256, U256)> {
    if d == U256::ZERO {
        return None;
    }
    if d.hi == 0 {
        let v = d.lo;
        let (qh, rh) = (n.hi / v, n.hi % v);
        let (ql, r) = div_wide(rh, n.lo, v);
        return Some((U256 { hi: qh, lo: ql }, U256::from_u128(r)));
    }
    if n < d {
        return Some((U256::ZERO, n));
    }
    // d >= 2^128, so the quotient is below 2^128. Estimate it from d's top 128 bits, rounded up so the estimate is never too
    // big, then correct: the estimate is short by at most four.
    let k = 128 - d.hi.leading_zeros();
    let d_top = d.shr(k).lo;
    let n_top = n.shr(k);
    let mut q = match d_top.checked_add(1) {
        Some(div) => div_rem(n_top, U256::from_u128(div))?.0.to_u128()?,
        None => n_top.hi,
    };
    let mut r = n.checked_sub(d.checked_mul_u128(q)?)?;
    while r >= d {
        r = r.checked_sub(d)?;
        q += 1;
    }
    Some((U256::from_u128(q), r))
}

/// floor(a * b / d), or None when d is zero or the result exceeds u128.
fn mul_div_floor(a: u128, b: u128, d: u128) -> Option<u128> {
    if d == 0 {
        return None;
    }
    let p = U256::mul(a, b);
    if p.hi >= d {
        return None;
    }
    Some(div_wide(p.hi, p.lo, d).0)
}

/// ceil(a * b / d), or None when d is zero or the result exceeds u128.
fn mul_div_ceil(a: u128, b: u128, d: u128) -> Option<u128> {
    if d == 0 {
        return None;
    }
    let p = U256::mul(a, b);
    if p.hi >= d {
        return None;
    }
    let (q, r) = div_wide(p.hi, p.lo, d);
    if r == 0 {
        Some(q)
    } else {
        q.checked_add(1)
    }
}

/// ceil(a / d) for d > 0, without the a + d - 1 overflow.
fn ceil_div(a: u128, d: u128) -> u128 {
    a / d + (a % d != 0) as u128
}

/// floor(sqrt(n)), digit by digit (shifts, adds and compares only).
fn isqrt(n: U256) -> u128 {
    if n == U256::ZERO {
        return 0;
    }
    let (mut rem, mut root) = (n, U256::ZERO);
    let mut bit = U256::ONE.checked_shl((n.bits() - 1) & !1).unwrap_or(U256::ZERO);
    while bit != U256::ZERO {
        let trial = root.checked_add(bit).unwrap_or(U256 { hi: u128::MAX, lo: u128::MAX });
        if rem >= trial {
            rem = rem.checked_sub(trial).unwrap_or(U256::ZERO);
            root = root.shr(1).checked_add(bit).unwrap_or(U256::ZERO);
        } else {
            root = root.shr(1);
        }
        bit = bit.shr(2);
    }
    root.lo
}

// ------------------------------------------------------------------------------------------------ Token-2022 transfer fee
/// A Token-2022 mint's transfer fee: `bps` of each transfer, rounded up, at most `max_fee`. `bps == 0` is a mint without one.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TransferFee {
    pub bps: u16,
    pub max_fee: u64,
}

impl TransferFee {
    pub const NONE: TransferFee = TransferFee { bps: 0, max_fee: u64::MAX };

    fn check(&self) -> Result<(), AmmError> {
        if self.bps as u32 > TRANSFER_FEE_BPS_DENOM {
            return Err(AmmError::Invalid("a transfer fee above 100 %"));
        }
        Ok(())
    }

    /// The fee a transfer of `amount` pays (never more than `amount`, as `bps` is at most 100 %).
    pub fn fee(&self, amount: u64) -> u64 {
        if self.bps == 0 || amount == 0 {
            return 0;
        }
        (ceil_div(amount as u128 * self.bps as u128, TRANSFER_FEE_BPS_DENOM as u128) as u64).min(self.max_fee)
    }
}

// ------------------------------------------------------------------------------------------------ constant product
/// A constant-product pool, as seen by a swap from `reserve_in`'s token to `reserve_out`'s. The pool fee is fee_num / fee_den,
/// rounded up, taken from the input (Raydium AMM v4 and CPMM) or, with `fee_on_output`, from the output (PumpSwap's sell side).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CpmmPool {
    pub reserve_in: u64,
    pub reserve_out: u64,
    pub fee_num: u64,
    pub fee_den: u64,
    pub fee_on_output: bool,
    pub transfer_in: TransferFee,
    pub transfer_out: TransferFee,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CpmmQuote {
    /// What reached the pool after the input mint's transfer fee.
    pub amount_in_pool: u64,
    /// The pool fee (in the input token, or the output token with `fee_on_output`).
    pub fee: u64,
    /// What the pool pays out.
    pub amount_out: u64,
    /// What arrives after the output mint's transfer fee.
    pub amount_out_net: u64,
}

fn cpmm_check(p: &CpmmPool) -> Result<(), AmmError> {
    if p.reserve_in == 0 || p.reserve_out == 0 {
        return Err(AmmError::ZeroLiquidity);
    }
    if p.fee_den == 0 || p.fee_num >= p.fee_den {
        return Err(AmmError::Invalid("the pool fee must be below 100 % (fee_num < fee_den)"));
    }
    p.transfer_in.check()?;
    p.transfer_out.check()
}

/// u64 * u64 fits a u128, and a reserve plus an input fits too, so nothing here can overflow.
fn cpmm_run(p: &CpmmPool, amount_in: u64) -> CpmmQuote {
    let amount_in_pool = amount_in - p.transfer_in.fee(amount_in);
    let (ri, ro, x) = (p.reserve_in as u128, p.reserve_out as u128, amount_in_pool as u128);
    let (num, den) = (p.fee_num as u128, p.fee_den as u128);
    let (fee, out) = if p.fee_on_output {
        let gross = ro * x / (ri + x);
        let fee = ceil_div(gross * num, den);
        (fee, gross - fee)
    } else {
        let fee = ceil_div(x * num, den);
        let after = x - fee;
        (fee, ro * after / (ri + after))
    };
    let out = out as u64;
    CpmmQuote { amount_in_pool, fee: fee as u64, amount_out: out, amount_out_net: out - p.transfer_out.fee(out) }
}

/// An exact-input swap through a constant-product pool.
pub fn cpmm_quote(p: &CpmmPool, amount_in: u64) -> Result<CpmmQuote, AmmError> {
    cpmm_check(p)?;
    Ok(cpmm_run(p, amount_in))
}

/// `cpmm_quote` with the fee on the input and no transfer fees: the output alone.
pub fn swap_cpmm(amount_in: u64, reserve_in: u64, reserve_out: u64, fee_num: u64, fee_den: u64) -> Result<u64, AmmError> {
    let pool = CpmmPool { reserve_in, reserve_out, fee_num, fee_den, fee_on_output: false, transfer_in: TransferFee::NONE, transfer_out: TransferFee::NONE };
    Ok(cpmm_quote(&pool, amount_in)?.amount_out)
}

// ------------------------------------------------------------------------------------------------ concentrated liquidity
/// An initialised tick: its sqrt price (Q64.64) and the liquidity it adds when crossed upward (removes when crossed downward).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Tick {
    pub sqrt_price_x64: u128,
    pub liquidity_net: i128,
}

/// A concentrated-liquidity pool in a swap's view. `a_to_b` sells token A (the price falls); otherwise token B is sold (it rises).
/// `ticks` are the initialised ticks the swap may cross, nearest first, strictly in the swap's direction (one at the current price
/// may lead an `a_to_b` list), and must include every one between the current price and `sqrt_price_limit_x64`. A stretch with no
/// liquidity before a listed tick is crossed for free, as on chain; one with no tick left before the limit is a refusal. The fee for the
/// stretch before the k-th crossing is `segment_fee_ppm[k]` when given (an adaptive-fee schedule, one entry per stretch), else
/// `fee_ppm`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClmmPool {
    pub sqrt_price_x64: u128,
    pub liquidity: u128,
    pub ticks: Vec<Tick>,
    pub a_to_b: bool,
    pub fee_ppm: u32,
    pub sqrt_price_limit_x64: u128,
    pub segment_fee_ppm: Vec<u32>,
    pub transfer_in: TransferFee,
    pub transfer_out: TransferFee,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClmmQuote {
    pub amount_in_pool: u64,
    /// What the swap consumed, pool fee included: all of `amount_in_pool` unless `exhausted`.
    pub amount_in_used: u64,
    pub fee: u64,
    pub amount_out: u64,
    pub amount_out_net: u64,
    pub sqrt_price_end_x64: u128,
    pub liquidity_end: u128,
    pub ticks_crossed: u32,
    /// The limit was reached with input left over: the band the caller described holds no more.
    pub exhausted: bool,
}

fn sqrt_in_range(v: u128) -> bool {
    (MIN_SQRT_PRICE_X64..=MAX_SQRT_PRICE_X64).contains(&v)
}

fn clmm_check(p: &ClmmPool) -> Result<(), AmmError> {
    let s = p.sqrt_price_x64;
    if !sqrt_in_range(s) {
        return Err(AmmError::Invalid("sqrt price out of range"));
    }
    let limit = p.sqrt_price_limit_x64;
    if !sqrt_in_range(limit) || if p.a_to_b { limit >= s } else { limit <= s } {
        return Err(AmmError::Invalid("the price limit must lie in range, beyond the current price in the swap's direction"));
    }
    if p.fee_ppm >= CLMM_FEE_DENOM {
        return Err(AmmError::Invalid("fee_ppm must be below 1,000,000"));
    }
    if p.ticks.len() > MAX_TICKS {
        return Err(AmmError::Invalid("too many ticks"));
    }
    let mut prev = s;
    for (i, t) in p.ticks.iter().enumerate() {
        let v = t.sqrt_price_x64;
        if !sqrt_in_range(v) {
            return Err(AmmError::Invalid("tick sqrt price out of range"));
        }
        let ordered = if p.a_to_b { if i == 0 { v <= prev } else { v < prev } } else { v > prev };
        if !ordered {
            return Err(AmmError::Invalid("ticks must run strictly in the swap's direction from the current price"));
        }
        prev = v;
    }
    if !p.segment_fee_ppm.is_empty() && p.segment_fee_ppm.len() != p.ticks.len() + 1 {
        return Err(AmmError::Invalid("segment_fee_ppm needs one fee per stretch (len(ticks) + 1), or none"));
    }
    if p.segment_fee_ppm.iter().any(|f| *f >= CLMM_FEE_DENOM) {
        return Err(AmmError::Invalid("segment fee_ppm must be below 1,000,000"));
    }
    p.transfer_in.check()?;
    p.transfer_out.check()
}

/// Token A between two sqrt prices: L * (hi - lo) * 2^64 / (lo * hi), rounded as asked; None when it exceeds u128.
/// Computed as one division by hi, then one by lo: nested floors (or ceilings) of positive integers equal the single one.
fn delta_a(lo: u128, hi: u128, liquidity: u128, round_up: bool) -> Option<u128> {
    let n = U256::mul(liquidity, hi - lo);
    let (q1, r1) = div_wide(n.hi, n.lo, hi); // n < liquidity * hi, so n.hi < hi
    let (f, fr) = div_wide(r1 >> 64, r1 << 64, hi); // r1 * 2^64 / hi, below 2^64 since r1 < hi
    let frac = if round_up && fr != 0 { f + 1 } else { f };
    let y = U256::shl64(q1).checked_add(U256::from_u128(frac))?;
    let (q, r) = div_rem(y, U256::from_u128(lo))?;
    let q = q.to_u128()?;
    if round_up && r != U256::ZERO {
        q.checked_add(1)
    } else {
        Some(q)
    }
}

/// Token B between two sqrt prices: L * (hi - lo) / 2^64, rounded as asked; None when it exceeds u128.
fn delta_b(lo: u128, hi: u128, liquidity: u128, round_up: bool) -> Option<u128> {
    let n = U256::mul(liquidity, hi - lo);
    let q = n.shr(64).to_u128()?;
    if round_up && n.lo & LO64 != 0 {
        q.checked_add(1)
    } else {
        Some(q)
    }
}

/// The sqrt price after `amount` (already net of the pool fee) goes in from `s`. Selling A rounds the price up (the pool keeps
/// the rounding): ceil(L s 2^64 / (L 2^64 + amount s)) = s - floor(amount s^2 / (L 2^64 + amount s)), which stays inside 256 bits
/// because s < 2^96 and amount < 2^64. Selling B rounds down: s + floor(amount 2^64 / L).
fn next_sqrt_from_input(s: u128, liquidity: u128, amount: u128, a_to_b: bool) -> Option<u128> {
    if a_to_b {
        let num = U256::mul(s, s).checked_mul_u128(amount)?;
        let den = U256::shl64(liquidity).checked_add(U256::mul(amount, s))?;
        s.checked_sub(div_rem(num, den)?.0.to_u128()?)
    } else {
        s.checked_add((amount << 64) / liquidity)
    }
}

struct Step {
    next: u128,
    amount_in: u64,
    amount_out: u64,
    fee: u64,
}

/// One exact-input swap step from `s` toward `target` within constant liquidity: the protocol's step rule. The fee comes off the
/// remaining input first (rounded so the pool keeps the remainder); if what is left reaches the target, the input is exactly what
/// the target needs (rounded up) and the fee is ceil(amount_in * fee / (10^6 - fee)); otherwise the price moves as far as the
/// input takes it and the fee is everything not swapped.
fn clmm_step(s: u128, target: u128, liquidity: u128, remaining: u64, fee_ppm: u32, a_to_b: bool) -> Result<Step, AmmError> {
    let denom = CLMM_FEE_DENOM as u128;
    let less_fee = remaining as u128 * (denom - fee_ppm as u128) / denom;
    let to_target = if a_to_b { delta_a(target, s, liquidity, true) } else { delta_b(s, target, liquidity, true) };
    let reached = matches!(to_target, Some(v) if v <= less_fee);
    let next = if reached { target } else { next_sqrt_from_input(s, liquidity, less_fee, a_to_b).ok_or(AmmError::Internal)? };
    if next < s.min(target) || next > s.max(target) {
        return Err(AmmError::Internal);
    }
    let amount_in = match (reached, to_target) {
        (true, Some(v)) => v,
        _ => if a_to_b { delta_a(next, s, liquidity, true) } else { delta_b(s, next, liquidity, true) }.ok_or(AmmError::Internal)?,
    };
    if amount_in > remaining as u128 {
        return Err(AmmError::Internal);
    }
    let amount_out = if a_to_b { delta_b(next, s, liquidity, false) } else { delta_a(s, next, liquidity, false) };
    let amount_out = amount_out.filter(|v| *v <= u64::MAX as u128).ok_or(AmmError::Overflow)?;
    let fee = if next != target {
        remaining as u128 - amount_in
    } else {
        mul_div_ceil(amount_in, fee_ppm as u128, denom - fee_ppm as u128).ok_or(AmmError::Internal)?
    };
    if amount_in + fee > remaining as u128 {
        return Err(AmmError::Internal);
    }
    Ok(Step { next, amount_in: amount_in as u64, amount_out: amount_out as u64, fee: fee as u64 })
}

/// Liquidity after crossing a tick: L - net moving down (a_to_b), L + net moving up; None outside 0..=u128::MAX.
fn cross(liquidity: u128, net: i128, a_to_b: bool) -> Option<u128> {
    if (net >= 0) != a_to_b {
        liquidity.checked_add(net.unsigned_abs())
    } else {
        liquidity.checked_sub(net.unsigned_abs())
    }
}

fn clmm_run(p: &ClmmPool, amount_in: u64) -> Result<ClmmQuote, AmmError> {
    let amount_in_pool = amount_in - p.transfer_in.fee(amount_in);
    let limit = p.sqrt_price_limit_x64;
    let (mut s, mut liquidity, mut remaining) = (p.sqrt_price_x64, p.liquidity, amount_in_pool);
    let (mut used, mut fee, mut out, mut i) = (0u64, 0u64, 0u64, 0usize);
    while remaining > 0 && s != limit {
        let tick = p.ticks.get(i).filter(|t| if p.a_to_b { t.sqrt_price_x64 >= limit } else { t.sqrt_price_x64 <= limit });
        let target = tick.map_or(limit, |t| t.sqrt_price_x64);
        if target != s && liquidity == 0 {
            // No liquidity between here and the next tick: the venue's step moves the price there for nothing (no input, no
            // output, no fee) and crosses it. With no tick left before the limit, the input could only buy nothing: refused.
            if tick.is_none() {
                return Err(AmmError::ZeroLiquidity);
            }
            s = target;
        } else if target != s {
            let fee_ppm = if p.segment_fee_ppm.is_empty() { p.fee_ppm } else { p.segment_fee_ppm[i] };
            let step = clmm_step(s, target, liquidity, remaining, fee_ppm, p.a_to_b)?;
            let spent = step.amount_in + step.fee;
            remaining -= spent;
            used += spent;
            fee += step.fee;
            out = out.checked_add(step.amount_out).ok_or(AmmError::Overflow)?;
            s = step.next;
        }
        if let Some(t) = tick {
            if s == target {
                liquidity = cross(liquidity, t.liquidity_net, p.a_to_b).ok_or(AmmError::LiquidityOutOfRange)?;
                i += 1;
            }
        }
    }
    Ok(ClmmQuote {
        amount_in_pool,
        amount_in_used: used,
        fee,
        amount_out: out,
        amount_out_net: out - p.transfer_out.fee(out),
        sqrt_price_end_x64: s,
        liquidity_end: liquidity,
        ticks_crossed: i as u32,
        exhausted: remaining > 0,
    })
}

/// An exact-input swap through a concentrated-liquidity pool, crossing ticks until the input is spent or the limit is reached
/// (then `exhausted`, with the partial fill reported).
pub fn clmm_quote(p: &ClmmPool, amount_in: u64) -> Result<ClmmQuote, AmmError> {
    clmm_check(p)?;
    clmm_run(p, amount_in)
}

// ------------------------------------------------------------------------------------------------ Meteora DLMM
/// A bin: its id, its price (token Y per token X, Q64.64) and its reserves.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Bin {
    pub bin_id: i32,
    pub price_x64: u128,
    pub reserve_x: u64,
    pub reserve_y: u64,
}

/// The pool's fee parameters and volatility state as stored on chain (static parameters, then the variable ones).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DlmmFeeParams {
    pub base_factor: u16,
    pub base_fee_power_factor: u8,
    pub filter_period: u16,
    pub decay_period: u16,
    pub reduction_factor: u16,
    pub variable_fee_control: u32,
    pub max_volatility_accumulator: u32,
    pub volatility_accumulator: u32,
    pub volatility_reference: u32,
    pub index_reference: i32,
    pub last_update_timestamp: i64,
}

/// A DLMM pool in a swap's view. `swap_for_y` sells X for Y: bins are walked from the active bin downward (ids and prices strictly
/// falling); otherwise upward. A bin not listed is empty. The variable fee depends on the time since the pool's last update,
/// measured against `clock_unix_ts` (the slot's clock, given by the caller: this kernel never reads a wall clock).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DlmmPool {
    pub active_id: i32,
    pub bin_step: u16,
    pub bins: Vec<Bin>,
    pub swap_for_y: bool,
    pub clock_unix_ts: i64,
    pub params: DlmmFeeParams,
    pub transfer_in: TransferFee,
    pub transfer_out: TransferFee,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DlmmQuote {
    pub amount_in_pool: u64,
    pub amount_in_used: u64,
    pub fee: u64,
    pub amount_out: u64,
    pub amount_out_net: u64,
    pub active_id_end: i32,
    pub bins_used: u32,
    /// Every bin given was spent with input left over.
    pub exhausted: bool,
    pub volatility_accumulator_end: u32,
}

/// The volatility references after the swap's reference update (Meteora's rule): past the filter period the index reference moves
/// to the active bin, and the volatility reference decays (inside the decay period) or resets (after it).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct DlmmRefs {
    index_reference: i32,
    volatility_reference: u32,
    base_fee_rate: u128,
}

fn dlmm_ready(p: &DlmmPool) -> Result<DlmmRefs, AmmError> {
    if p.bin_step == 0 {
        return Err(AmmError::Invalid("bin_step must be positive"));
    }
    let power = p.params.base_fee_power_factor;
    if power > DLMM_MAX_BASE_FEE_POWER {
        return Err(AmmError::Invalid("base_fee_power_factor must be at most 9"));
    }
    let scale = 10u128.checked_pow(u32::from(power)).ok_or(AmmError::Overflow)?;
    let base_fee_rate = (u128::from(p.params.base_factor) * u128::from(p.bin_step) * 10)
        .checked_mul(scale).ok_or(AmmError::Overflow)?;
    if p.params.reduction_factor as u128 > DLMM_BASIS_POINT_MAX {
        return Err(AmmError::Invalid("reduction_factor above 10,000"));
    }
    if p.bins.len() > MAX_BINS {
        return Err(AmmError::Invalid("too many bins"));
    }
    let mut prev: Option<&Bin> = None;
    for bin in &p.bins {
        if bin.price_x64 == 0 {
            return Err(AmmError::Invalid("a bin price must be positive"));
        }
        let ordered = match prev {
            None => if p.swap_for_y { bin.bin_id <= p.active_id } else { bin.bin_id >= p.active_id },
            Some(q) => if p.swap_for_y {
                bin.bin_id < q.bin_id && bin.price_x64 < q.price_x64
            } else {
                bin.bin_id > q.bin_id && bin.price_x64 > q.price_x64
            },
        };
        if !ordered {
            return Err(AmmError::Invalid("bins must run strictly in the swap's direction from the active bin"));
        }
        prev = Some(bin);
    }
    p.transfer_in.check()?;
    p.transfer_out.check()?;
    let elapsed = p
        .clock_unix_ts
        .checked_sub(p.params.last_update_timestamp)
        .filter(|e| *e >= 0)
        .ok_or(AmmError::Invalid("the clock is before the pool's last update"))?;
    let mut refs = DlmmRefs { index_reference: p.params.index_reference, volatility_reference: p.params.volatility_reference, base_fee_rate };
    if elapsed >= p.params.filter_period as i64 {
        refs.index_reference = p.active_id;
        refs.volatility_reference = if elapsed < p.params.decay_period as i64 {
            let v = p.params.volatility_accumulator as u64 * p.params.reduction_factor as u64;
            if v > u32::MAX as u64 {
                return Err(AmmError::Invalid("the decayed volatility reference overflows a u32"));
            }
            (v / DLMM_BASIS_POINT_MAX as u64) as u32
        } else {
            0
        };
    }
    Ok(refs)
}

/// Base fee plus ceil(control * (va * bin_step)^2 / 10^11), capped at 10 % (parts per 10^9).
fn dlmm_fee_rate(va: u32, bin_step: u16, base: u128, control: u32) -> Result<u128, AmmError> {
    let variable = if control > 0 {
        let x = va as u128 * bin_step as u128;
        let v = (control as u128).checked_mul(x * x).ok_or(AmmError::Overflow)?;
        v.checked_add(DLMM_VARIABLE_FEE_SCALE - 1).ok_or(AmmError::Overflow)? / DLMM_VARIABLE_FEE_SCALE
    } else {
        0
    };
    Ok(base.checked_add(variable).ok_or(AmmError::Overflow)?.min(DLMM_MAX_FEE_RATE))
}

/// One bin's exact-input swap (Meteora's rule): if the input covers the whole bin plus its fee, the bin is emptied and the fee is
/// ceil(max_in * rate / (10^9 - rate)); otherwise the fee is ceil(input * rate / 10^9) and the rest is swapped at the bin price,
/// rounded down and never more than the bin holds. Returns (input used, fee, output).
fn dlmm_bin_swap(remaining: u64, price: u128, reserve_out: u64, rate: u128, swap_for_y: bool) -> Result<(u64, u64, u64), AmmError> {
    let one = 1u128 << Q64_SHIFT;
    let max_in = if swap_for_y { mul_div_ceil(reserve_out as u128, one, price) } else { mul_div_ceil(reserve_out as u128, price, one) };
    let max_in = max_in.filter(|v| *v <= u64::MAX as u128).ok_or(AmmError::Overflow)?;
    let max_fee = ceil_div(max_in * rate, DLMM_FEE_PRECISION - rate);
    let with_fees = max_in + max_fee;
    if with_fees > u64::MAX as u128 {
        return Err(AmmError::Overflow);
    }
    if remaining as u128 >= with_fees {
        return Ok((with_fees as u64, max_fee as u64, reserve_out));
    }
    let fee = ceil_div(remaining as u128 * rate, DLMM_FEE_PRECISION);
    let after = remaining as u128 - fee;
    let out = if swap_for_y { mul_div_floor(after, price, one) } else { mul_div_floor(after, one, price) };
    let out = out.filter(|v| *v <= u64::MAX as u128).ok_or(AmmError::Overflow)?;
    Ok((remaining, fee as u64, (out as u64).min(reserve_out)))
}

fn dlmm_run(p: &DlmmPool, refs: DlmmRefs, amount_in: u64) -> Result<DlmmQuote, AmmError> {
    let amount_in_pool = amount_in - p.transfer_in.fee(amount_in);
    let mut remaining = amount_in_pool;
    let (mut used, mut fee, mut out, mut bins_used) = (0u64, 0u64, 0u64, 0u32);
    let (mut active_id_end, mut va_end) = (p.active_id, p.params.volatility_accumulator);
    if remaining > 0 {
        for bin in &p.bins {
            let delta = (refs.index_reference as i64 - bin.bin_id as i64).unsigned_abs();
            let va = refs.volatility_reference as u64 + delta * DLMM_BASIS_POINT_MAX as u64;
            va_end = va.min(p.params.max_volatility_accumulator as u64) as u32;
            active_id_end = bin.bin_id;
            let reserve_out = if p.swap_for_y { bin.reserve_y } else { bin.reserve_x };
            if reserve_out > 0 {
                let rate = dlmm_fee_rate(va_end, p.bin_step, refs.base_fee_rate, p.params.variable_fee_control)?;
                let (u, f, o) = dlmm_bin_swap(remaining, bin.price_x64, reserve_out, rate, p.swap_for_y)?;
                remaining -= u;
                used += u;
                fee += f;
                bins_used += 1;
                out = out.checked_add(o).ok_or(AmmError::Overflow)?;
            }
            if remaining == 0 {
                break;
            }
        }
    }
    Ok(DlmmQuote {
        amount_in_pool,
        amount_in_used: used,
        fee,
        amount_out: out,
        amount_out_net: out - p.transfer_out.fee(out),
        active_id_end,
        bins_used,
        exhausted: remaining > 0,
        volatility_accumulator_end: va_end,
    })
}

/// An exact-input swap through a DLMM pool, bin by bin in the swap's direction, each bin charged the fee its distance from the
/// index reference sets. Spending every bin given with input left is `exhausted` (the partial fill is reported).
pub fn dlmm_quote(p: &DlmmPool, amount_in: u64) -> Result<DlmmQuote, AmmError> {
    let refs = dlmm_ready(p)?;
    dlmm_run(p, refs, amount_in)
}

// ------------------------------------------------------------------------------------------------ cycles
/// One hop of a cycle: the pool and its direction (each pool carries its own).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Hop {
    Cpmm(CpmmPool),
    Clmm(ClmmPool),
    Dlmm(DlmmPool),
}

enum Ready<'a> {
    Cpmm(&'a CpmmPool),
    Clmm(&'a ClmmPool),
    Dlmm(&'a DlmmPool, DlmmRefs),
}

impl Hop {
    fn ready(&self) -> Result<Ready<'_>, AmmError> {
        Ok(match self {
            Hop::Cpmm(p) => {
                cpmm_check(p)?;
                Ready::Cpmm(p)
            }
            Hop::Clmm(p) => {
                clmm_check(p)?;
                Ready::Clmm(p)
            }
            Hop::Dlmm(p) => Ready::Dlmm(p, dlmm_ready(p)?),
        })
    }
}

impl Ready<'_> {
    /// What this hop delivers for `amount`, or None when it refuses or cannot fill the amount in full.
    fn out_net(&self, amount: u64) -> Option<u64> {
        match self {
            Ready::Cpmm(p) => Some(cpmm_run(p, amount).amount_out_net),
            Ready::Clmm(p) => clmm_run(p, amount).ok().filter(|q| !q.exhausted).map(|q| q.amount_out_net),
            Ready::Dlmm(p, refs) => dlmm_run(p, *refs, amount).ok().filter(|q| !q.exhausted).map(|q| q.amount_out_net),
        }
    }
}

/// The fee-adjusted cycle prescreen: for 2-4 hops of (spot price, Q64.64, output per input; fee_num; fee_den), the product of
/// every price and every (1 - fee), in Q64.64, each step rounded down, so the product never overstates the cycle. Returns whether
/// it is strictly above one, and the product. A zero price, a fee of 100 % or more, or a product beyond u128 is a refusal.
pub fn cycle_fee_prescreen(hops: &[(u128, u64, u64)]) -> Result<(bool, u128), AmmError> {
    if !(MIN_HOPS..=MAX_HOPS).contains(&hops.len()) {
        return Err(AmmError::Invalid("a cycle has 2 to 4 hops"));
    }
    for &(price, num, den) in hops {
        if price == 0 {
            return Err(AmmError::Invalid("a hop price must be positive"));
        }
        if den == 0 || num >= den {
            return Err(AmmError::Invalid("a hop fee must be below 100 % (fee_num < fee_den)"));
        }
    }
    let one = 1u128 << Q64_SHIFT;
    let mut acc = one;
    for &(price, num, den) in hops {
        acc = mul_div_floor(acc, price, one).ok_or(AmmError::Overflow)?;
        acc = mul_div_floor(acc, (den - num) as u128, den as u128).ok_or(AmmError::Overflow)?;
    }
    Ok((acc > one, acc))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CycleBorrow {
    pub borrow: u64,
    /// What the last hop delivers.
    pub amount_out: u64,
    /// `flash_fee(borrow, ...)`: the lender's fee and its referral share (up to twice the borrow, so wider than a u64).
    pub flash_fee: u128,
    /// amount_out - borrow - flash_fee.
    pub profit: i128,
    /// How many borrows were priced end to end.
    pub evaluations: u32,
    /// The two-constant-product-hop closed form, clamped to the range (None for any other cycle).
    pub closed_form_borrow: Option<u64>,
}

/// out(x) = alpha x / (beta + gamma x) for a constant-product hop without transfer fees (fee on the input: alpha = g R_out,
/// beta = d R_in, gamma = g; on the output, gamma = d, with g = d - fee_num and d = fee_den <= u32::MAX).
fn cpmm_mobius(p: &CpmmPool) -> Option<(u128, u128, u128)> {
    if p.transfer_in.bps != 0 || p.transfer_out.bps != 0 || p.fee_den > u32::MAX as u64 {
        return None;
    }
    let (g, d) = ((p.fee_den - p.fee_num) as u128, p.fee_den as u128);
    Some((g * p.reserve_out as u128, d * p.reserve_in as u128, if p.fee_on_output { d } else { g }))
}

/// The flash-loan fee on `borrow` (Kamino's rule): the protocol fee ceil(borrow * num / den) (num / den is the reserve's
/// flashLoanFeeSf over 2^60, or any exact rate), plus, when a referrer takes `referral_bps` of it, ceil(fee * bps / 10^4) on
/// top. Both round up, so a positive rate on a positive borrow always costs at least one unit. For num <= den and bps <= 10^4
/// it is at most twice the borrow, and cannot overflow.
pub fn flash_fee(borrow: u64, num: u64, den: u64, referral_bps: u16) -> u128 {
    let protocol = ceil_div(borrow as u128 * num as u128, den as u128);
    protocol + ceil_div(protocol * referral_bps as u128, FLASH_REFERRAL_BPS_DENOM as u128)
}

/// The closed-form best borrow of two constant-product hops: their composition is A x / (B + C x) (A = a1 a2, B = b1 b2,
/// C = b2 c1 + c2 a1), a single virtual pool with reserves B/C in and A/C out, whose net after a flash fee phi is largest at
/// sqrt(B/C * A/C / (1 + phi)) - B/C. Here in Q32: rin = floor(B 2^32 / C) < 2^128, rout = floor(A 2^32 / C) < 2^96, and
/// x = (isqrt(floor(rin rout / (d + n)) * d) - rin) >> 32 (0 when that is not positive), with phi = n / d the fee rate and its
/// referral share (n = ffn (10^4 + bps), d = ffd 10^4); every value stays in 256 bits. A continuous optimum on rounded
/// reserves: the search prices it exactly, beside its own candidates.
fn closed_form_borrow(ready: &[Ready<'_>], ffn: u64, ffd: u64, referral_bps: u16) -> Result<Option<u128>, AmmError> {
    let (p1, p2) = match ready {
        [Ready::Cpmm(p1), Ready::Cpmm(p2)] => (p1, p2),
        _ => return Ok(None),
    };
    let (Some((a1, b1, c1)), Some((a2, b2, c2))) = (cpmm_mobius(p1), cpmm_mobius(p2)) else {
        return Ok(None);
    };
    let (big_a, big_b) = (U256::mul(a1, a2), U256::mul(b1, b2));
    let big_c = U256::mul(b2, c1).checked_add(U256::mul(c2, a1)).ok_or(AmmError::Internal)?;
    let rin = div_rem(big_b.checked_shl(CLOSED_FORM_Q).ok_or(AmmError::Internal)?, big_c).ok_or(AmmError::Internal)?.0;
    let rout = div_rem(big_a.checked_shl(CLOSED_FORM_Q).ok_or(AmmError::Internal)?, big_c).ok_or(AmmError::Internal)?.0;
    let (rin, rout) = (rin.to_u128().ok_or(AmmError::Internal)?, rout.to_u128().ok_or(AmmError::Internal)?);
    let denom = FLASH_REFERRAL_BPS_DENOM as u128;
    let (n, d) = (ffn as u128 * (denom + referral_bps as u128), ffd as u128 * denom);
    let scaled = div_rem(U256::mul(rin, rout), U256::from_u128(d + n)).ok_or(AmmError::Internal)?.0;
    let root = isqrt(scaled.checked_mul_u128(d).ok_or(AmmError::Internal)?);
    Ok(Some(if root > rin { (root - rin) >> CLOSED_FORM_Q } else { 0 }))
}

type Priced = Option<(i128, u64, u128)>;

fn better(p: &Priced, q: &Priced) -> bool {
    match (p, q) {
        (Some(a), Some(b)) => a.0 > b.0,
        (Some(_), None) => true,
        _ => false,
    }
}

/// The borrow in [borrow_min, borrow_max] that maximises the cycle's exact net, out - borrow - flash_fee(borrow, flash_fee_num,
/// flash_fee_den, flash_referral_bps) (Kamino's fee, rounded up; the caller gives the reserve's rate, nothing is assumed). Each borrow is priced end
/// to end through the hops' exact quotes; one that a hop refuses or cannot fill in full is infeasible. The search is a discrete
/// golden section (exact for a unimodal net) that always narrows to SEARCH_BRUTE_WIDTH in O(log width) prices, and then tries
/// the at most SEARCH_BRUTE_WIDTH + 1 borrows left point by point, beside the closed
/// form for two constant-product hops. The best net wins, the smaller borrow on a tie. A hop that is invalid in itself refuses the
/// whole call, as does a range with no feasible borrow.
pub fn optimal_cycle_borrow(
    hops: &[Hop],
    flash_fee_num: u64,
    flash_fee_den: u64,
    flash_referral_bps: u16,
    borrow_min: u64,
    borrow_max: u64,
) -> Result<CycleBorrow, AmmError> {
    if !(MIN_HOPS..=MAX_HOPS).contains(&hops.len()) {
        return Err(AmmError::Invalid("a cycle has 2 to 4 hops"));
    }
    if flash_fee_den == 0 || flash_fee_num > flash_fee_den {
        return Err(AmmError::Invalid("the flash fee must be at most 100 % (flash_fee_num <= flash_fee_den)"));
    }
    if flash_referral_bps as u32 > FLASH_REFERRAL_BPS_DENOM {
        return Err(AmmError::Invalid("a referral share above 100 %"));
    }
    if borrow_min > borrow_max {
        return Err(AmmError::Invalid("borrow_min above borrow_max"));
    }
    let ready = hops.iter().map(Hop::ready).collect::<Result<Vec<_>, _>>()?;
    let mut evaluations = 0u32;
    let mut price = |x: u64| -> Priced {
        evaluations += 1;
        let mut amount = x;
        for hop in &ready {
            amount = hop.out_net(amount)?;
        }
        let fee = flash_fee(x, flash_fee_num, flash_fee_den, flash_referral_bps);
        Some((amount as i128 - x as i128 - fee as i128, amount, fee))
    };
    // Integer probes cannot sit exactly at the golden ratio, and a kept probe's error grows by phi^2 relative to the interval
    // each step (the review's [0, 8_088_119_724_573_015_171] drifted out after a few dozen steps). A kept probe is reused only
    // while it lies in the middle half of the new interval and before the new probe; otherwise both are placed afresh. Every
    // compared pair then lies in that middle half, so each step cuts the interval to at most 3/4 and the loop always narrows to
    // SEARCH_BRUTE_WIDTH: at most ~154 steps of at most two prices each over the whole u64 range, ~1 price a step in practice.
    let step = |w: u64| ((w as u128 * GOLDEN_NUM / GOLDEN_DEN) as u64).max(w / 2 + 1);
    let central = |r: u64, a: u64, b: u64| {
        let (off, w) = ((r - a) as u128, (b - a) as u128);
        4 * off >= w && 4 * off <= 3 * w
    };
    let (mut a, mut b) = (borrow_min, borrow_max);
    if b - a > SEARCH_BRUTE_WIDTH {
        let (mut x1, mut x2) = (b - step(b - a), a + step(b - a));
        let (mut f1, mut f2) = (price(x1), price(x2));
        while b - a > SEARCH_BRUTE_WIDTH {
            if better(&f2, &f1) {
                (a, x1, f1) = (x1, x2, f2);
                if b - a <= SEARCH_BRUTE_WIDTH {
                    break;
                }
                x2 = a + step(b - a);
                if !(x1 < x2 && central(x1, a, b)) {
                    x1 = b - step(b - a);
                    f1 = price(x1);
                }
                f2 = price(x2);
            } else {
                (b, x2, f2) = (x2, x1, f1);
                if b - a <= SEARCH_BRUTE_WIDTH {
                    break;
                }
                x1 = b - step(b - a);
                if !(x1 < x2 && central(x2, a, b)) {
                    x2 = a + step(b - a);
                    f2 = price(x2);
                }
                f1 = price(x1);
            }
        }
    }
    let closed_form = closed_form_borrow(&ready, flash_fee_num, flash_fee_den, flash_referral_bps)?
        .map(|x| u64::try_from(x).unwrap_or(u64::MAX).clamp(borrow_min, borrow_max));
    let mut best: Option<(u64, (i128, u64, u128))> = None;
    for x in (a..=b).chain(closed_form) {
        if let Some(r) = price(x) {
            let wins = match best {
                None => true,
                Some((bx, br)) => match r.0.cmp(&br.0) {
                    Ordering::Greater => true,
                    Ordering::Equal => x < bx,
                    Ordering::Less => false,
                },
            };
            if wins {
                best = Some((x, r));
            }
        }
    }
    let (borrow, (profit, amount_out, flash_fee)) = best.ok_or(AmmError::NoFeasibleBorrow)?;
    Ok(CycleBorrow { borrow, amount_out, flash_fee, profit, evaluations, closed_form_borrow: closed_form })
}

/// Every rule and number the Python twin must share with this build before it hands a call here, as one line: the contract version
/// and the constants above, in this order. apex/core_bridge.py builds the same text from its own constants, and a stale or
/// different build is refused on any difference.
pub fn contract() -> String {
    let fields: [(&str, i128); 18] = [
        ("Q64_SHIFT", Q64_SHIFT as i128),
        ("MIN_SQRT_PRICE_X64", MIN_SQRT_PRICE_X64 as i128),
        ("MAX_SQRT_PRICE_X64", MAX_SQRT_PRICE_X64 as i128),
        ("CLMM_FEE_DENOM", CLMM_FEE_DENOM as i128),
        ("DLMM_FEE_PRECISION", DLMM_FEE_PRECISION as i128),
        ("DLMM_MAX_FEE_RATE", DLMM_MAX_FEE_RATE as i128),
        ("DLMM_BASIS_POINT_MAX", DLMM_BASIS_POINT_MAX as i128),
        ("DLMM_VARIABLE_FEE_SCALE", DLMM_VARIABLE_FEE_SCALE as i128),
        ("TRANSFER_FEE_BPS_DENOM", TRANSFER_FEE_BPS_DENOM as i128),
        ("FLASH_REFERRAL_BPS_DENOM", FLASH_REFERRAL_BPS_DENOM as i128),
        ("MAX_TICKS", MAX_TICKS as i128),
        ("MAX_BINS", MAX_BINS as i128),
        ("MIN_HOPS", MIN_HOPS as i128),
        ("MAX_HOPS", MAX_HOPS as i128),
        ("GOLDEN_NUM", GOLDEN_NUM as i128),
        ("GOLDEN_DEN", GOLDEN_DEN as i128),
        ("SEARCH_BRUTE_WIDTH", SEARCH_BRUTE_WIDTH as i128),
        ("CLOSED_FORM_Q", CLOSED_FORM_Q as i128),
    ];
    let mut text = format!("solana_amm/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

/// The Python functions, registered into `apex_core` by `register` (feature "python"). Plain wrappers: the kernels above hold all
/// the logic. Every integer arrives as a Python object and is refused (TypeError) if it is a bool, Python's or numpy's; every
/// refusal of the kernel is a ValueError. Pools are the tuples apex/core_bridge.py builds (`_cpmm_pool`, `_clmm_pool`,
/// `_dlmm_pool`), field for field.
#[cfg(feature = "python")]
pub mod pybind {
    use pyo3::exceptions::{PyTypeError, PyValueError};
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyList, PyTuple};

    use super::{AmmError, Bin, ClmmPool, CpmmPool, DlmmFeeParams, DlmmPool, Hop, Tick, TransferFee, MAX_BINS, MAX_HOPS, MAX_TICKS};

    /// To PyO3's extractors a Python bool is an int, and numpy's bool carries an __index__, so either would pass as 1 or 0. PyO3
    /// extracts a `bool` only from those two, never from an int, so a successful `extract::<bool>()` is exactly the bool test.
    fn no_bool(value: &Bound<'_, PyAny>, what: &str) -> PyResult<()> {
        if value.is_instance_of::<PyBool>() || value.extract::<bool>().is_ok() {
            return Err(PyTypeError::new_err(format!("{what} must be an int, not a bool")));
        }
        Ok(())
    }

    fn flag(value: &Bound<'_, PyAny>, what: &str) -> PyResult<bool> {
        value.extract::<bool>().map_err(|_| PyTypeError::new_err(format!("{what} must be a bool")))
    }

    fn int_u16(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u16> {
        no_bool(value, what)?;
        value.extract::<u16>()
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

    fn int_i32(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i32> {
        no_bool(value, what)?;
        value.extract::<i32>()
    }

    fn int_i64(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i64> {
        no_bool(value, what)?;
        value.extract::<i64>()
    }

    fn int_i128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i128> {
        no_bool(value, what)?;
        value.extract::<i128>()
    }

    /// The items of a tuple or a list, at most `max` of them. Nothing else is taken: not bytes, bytearray or memoryview (which
    /// would read as small ints), not a numpy array, not a range or any other lazy sequence. The length is checked before a single
    /// item is read, so an oversized input costs nothing.
    fn items<'py>(value: &Bound<'py, PyAny>, what: &str, max: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let too_many = |n: usize| PyValueError::new_err(format!("{what}: {n} items, at most {max}"));
        if let Ok(t) = value.cast::<PyTuple>() {
            if t.len() > max {
                return Err(too_many(t.len()));
            }
            return Ok(t.iter().collect());
        }
        if let Ok(l) = value.cast::<PyList>() {
            if l.len() > max {
                return Err(too_many(l.len()));
            }
            return Ok(l.iter().collect());
        }
        Err(PyTypeError::new_err(format!("{what} must be a tuple or list")))
    }

    fn fields<'py>(value: &Bound<'py, PyAny>, what: &str, n: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let v = items(value, what, n)?;
        if v.len() != n {
            return Err(PyValueError::new_err(format!("{what} has {n} fields")));
        }
        Ok(v)
    }

    fn refusal(e: AmmError) -> PyErr {
        PyValueError::new_err(e.to_string())
    }

    fn transfer(f: &[Bound<'_, PyAny>]) -> PyResult<(TransferFee, TransferFee)> {
        Ok((
            TransferFee { bps: int_u16(&f[0], "transfer_fee_in_bps")?, max_fee: int_u64(&f[1], "transfer_fee_in_max")? },
            TransferFee { bps: int_u16(&f[2], "transfer_fee_out_bps")?, max_fee: int_u64(&f[3], "transfer_fee_out_max")? },
        ))
    }

    fn cpmm_pool(value: &Bound<'_, PyAny>) -> PyResult<CpmmPool> {
        let f = fields(value, "a CPMM pool", 9)?;
        let (transfer_in, transfer_out) = transfer(&f[5..9])?;
        Ok(CpmmPool {
            reserve_in: int_u64(&f[0], "reserve_in")?,
            reserve_out: int_u64(&f[1], "reserve_out")?,
            fee_num: int_u64(&f[2], "fee_num")?,
            fee_den: int_u64(&f[3], "fee_den")?,
            fee_on_output: flag(&f[4], "fee_on_output")?,
            transfer_in,
            transfer_out,
        })
    }

    fn clmm_pool(value: &Bound<'_, PyAny>) -> PyResult<ClmmPool> {
        let f = fields(value, "a CLMM pool", 11)?;
        let ticks = items(&f[2], "ticks", MAX_TICKS)?
            .iter()
            .map(|t| {
                let t = fields(t, "a tick", 2)?;
                Ok(Tick { sqrt_price_x64: int_u128(&t[0], "tick sqrt_price_x64")?, liquidity_net: int_i128(&t[1], "tick liquidity_net")? })
            })
            .collect::<PyResult<Vec<_>>>()?;
        let segment_fee_ppm = items(&f[6], "segment_fee_ppm", MAX_TICKS + 1)?.iter().map(|v| int_u32(v, "segment fee_ppm")).collect::<PyResult<Vec<_>>>()?;
        let (transfer_in, transfer_out) = transfer(&f[7..11])?;
        Ok(ClmmPool {
            sqrt_price_x64: int_u128(&f[0], "sqrt_price_x64")?,
            liquidity: int_u128(&f[1], "liquidity")?,
            ticks,
            a_to_b: flag(&f[3], "a_to_b")?,
            fee_ppm: int_u32(&f[4], "fee_ppm")?,
            sqrt_price_limit_x64: int_u128(&f[5], "sqrt_price_limit_x64")?,
            segment_fee_ppm,
            transfer_in,
            transfer_out,
        })
    }

    fn dlmm_pool(value: &Bound<'_, PyAny>) -> PyResult<DlmmPool> {
        let f = items(value, "a DLMM pool", 20)?;
        if f.len() < 19 {
            return Err(PyValueError::new_err("a DLMM pool has 19 or 20 fields"));
        }
        let base_fee_power_factor = match f.get(19) {
            Some(power) => u8::try_from(int_u16(power, "base_fee_power_factor")?)
                .map_err(|_| PyValueError::new_err("base_fee_power_factor is out of range"))?,
            None => 0,
        };
        let bins = items(&f[2], "bins", MAX_BINS)?
            .iter()
            .map(|b| {
                let b = fields(b, "a bin", 4)?;
                Ok(Bin {
                    bin_id: int_i32(&b[0], "bin_id")?,
                    price_x64: int_u128(&b[1], "bin price_x64")?,
                    reserve_x: int_u64(&b[2], "bin reserve_x")?,
                    reserve_y: int_u64(&b[3], "bin reserve_y")?,
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        let (transfer_in, transfer_out) = transfer(&f[15..19])?;
        Ok(DlmmPool {
            active_id: int_i32(&f[0], "active_id")?,
            bin_step: int_u16(&f[1], "bin_step")?,
            bins,
            swap_for_y: flag(&f[3], "swap_for_y")?,
            clock_unix_ts: int_i64(&f[4], "clock_unix_ts")?,
            params: DlmmFeeParams {
                base_factor: int_u16(&f[5], "base_factor")?,
                base_fee_power_factor,
                filter_period: int_u16(&f[6], "filter_period")?,
                decay_period: int_u16(&f[7], "decay_period")?,
                reduction_factor: int_u16(&f[8], "reduction_factor")?,
                variable_fee_control: int_u32(&f[9], "variable_fee_control")?,
                max_volatility_accumulator: int_u32(&f[10], "max_volatility_accumulator")?,
                volatility_accumulator: int_u32(&f[11], "volatility_accumulator")?,
                volatility_reference: int_u32(&f[12], "volatility_reference")?,
                index_reference: int_i32(&f[13], "index_reference")?,
                last_update_timestamp: int_i64(&f[14], "last_update_timestamp")?,
            },
            transfer_in,
            transfer_out,
        })
    }

    fn hop(value: &Bound<'_, PyAny>) -> PyResult<Hop> {
        let f = fields(value, "a hop", 2)?;
        let kind: String = f[0].extract().map_err(|_| PyTypeError::new_err("a hop's kind must be text"))?;
        match kind.as_str() {
            "cpmm" => Ok(Hop::Cpmm(cpmm_pool(&f[1])?)),
            "clmm" => Ok(Hop::Clmm(clmm_pool(&f[1])?)),
            "dlmm" => Ok(Hop::Dlmm(dlmm_pool(&f[1])?)),
            _ => Err(PyValueError::new_err("a hop's kind is cpmm, clmm or dlmm")),
        }
    }

    /// (amount_in_pool, fee, amount_out, amount_out_net).
    #[pyfunction]
    pub fn solana_cpmm_quote(amount_in: &Bound<'_, PyAny>, pool: &Bound<'_, PyAny>) -> PyResult<(u64, u64, u64, u64)> {
        let (amount, pool) = (int_u64(amount_in, "amount_in")?, cpmm_pool(pool)?);
        let q = super::cpmm_quote(&pool, amount).map_err(refusal)?;
        Ok((q.amount_in_pool, q.fee, q.amount_out, q.amount_out_net))
    }

    /// (amount_in_pool, amount_in_used, fee, amount_out, amount_out_net, sqrt_price_end_x64, liquidity_end, ticks_crossed, exhausted).
    #[pyfunction]
    pub fn solana_clmm_quote(amount_in: &Bound<'_, PyAny>, pool: &Bound<'_, PyAny>) -> PyResult<(u64, u64, u64, u64, u64, u128, u128, u32, bool)> {
        let (amount, pool) = (int_u64(amount_in, "amount_in")?, clmm_pool(pool)?);
        let q = super::clmm_quote(&pool, amount).map_err(refusal)?;
        Ok((q.amount_in_pool, q.amount_in_used, q.fee, q.amount_out, q.amount_out_net, q.sqrt_price_end_x64, q.liquidity_end, q.ticks_crossed, q.exhausted))
    }

    /// (amount_in_pool, amount_in_used, fee, amount_out, amount_out_net, active_id_end, bins_used, exhausted, volatility_accumulator_end).
    #[pyfunction]
    pub fn solana_dlmm_quote(amount_in: &Bound<'_, PyAny>, pool: &Bound<'_, PyAny>) -> PyResult<(u64, u64, u64, u64, u64, i32, u32, bool, u32)> {
        let (amount, pool) = (int_u64(amount_in, "amount_in")?, dlmm_pool(pool)?);
        let q = super::dlmm_quote(&pool, amount).map_err(refusal)?;
        Ok((q.amount_in_pool, q.amount_in_used, q.fee, q.amount_out, q.amount_out_net, q.active_id_end, q.bins_used, q.exhausted, q.volatility_accumulator_end))
    }

    /// (passed, product_q64) for hops of (price_q64, fee_num, fee_den).
    #[pyfunction]
    pub fn solana_cycle_prescreen(hops: &Bound<'_, PyAny>) -> PyResult<(bool, u128)> {
        let hops = items(hops, "hops", MAX_HOPS)?
            .iter()
            .map(|h| {
                let h = fields(h, "a prescreen hop", 3)?;
                Ok((int_u128(&h[0], "price_q64")?, int_u64(&h[1], "fee_num")?, int_u64(&h[2], "fee_den")?))
            })
            .collect::<PyResult<Vec<_>>>()?;
        super::cycle_fee_prescreen(&hops).map_err(refusal)
    }

    /// (borrow, amount_out, flash_fee, profit, evaluations, closed_form_borrow) for hops of (kind, pool).
    #[pyfunction]
    pub fn solana_optimal_cycle_borrow(
        hops: &Bound<'_, PyAny>,
        flash_fee_num: &Bound<'_, PyAny>,
        flash_fee_den: &Bound<'_, PyAny>,
        flash_referral_bps: &Bound<'_, PyAny>,
        borrow_min: &Bound<'_, PyAny>,
        borrow_max: &Bound<'_, PyAny>,
    ) -> PyResult<(u64, u64, u128, i128, u32, Option<u64>)> {
        let hops = items(hops, "hops", MAX_HOPS)?.iter().map(hop).collect::<PyResult<Vec<_>>>()?;
        let r = super::optimal_cycle_borrow(
            &hops,
            int_u64(flash_fee_num, "flash_fee_num")?,
            int_u64(flash_fee_den, "flash_fee_den")?,
            int_u16(flash_referral_bps, "flash_referral_bps")?,
            int_u64(borrow_min, "borrow_min")?,
            int_u64(borrow_max, "borrow_max")?,
        )
        .map_err(refusal)?;
        Ok((r.borrow, r.amount_out, r.flash_fee, r.profit, r.evaluations, r.closed_form_borrow))
    }

    #[pyfunction]
    pub fn solana_amm_contract() -> String {
        super::contract()
    }

    #[pyfunction]
    pub fn solana_dlmm_fee_power_max() -> u8 {
        super::DLMM_MAX_BASE_FEE_POWER
    }

    /// Called from py.rs's module initialiser.
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(solana_cpmm_quote, m)?)?;
        m.add_function(wrap_pyfunction!(solana_clmm_quote, m)?)?;
        m.add_function(wrap_pyfunction!(solana_dlmm_quote, m)?)?;
        m.add_function(wrap_pyfunction!(solana_cycle_prescreen, m)?)?;
        m.add_function(wrap_pyfunction!(solana_optimal_cycle_borrow, m)?)?;
        m.add_function(wrap_pyfunction!(solana_amm_contract, m)?)?;
        m.add_function(wrap_pyfunction!(solana_dlmm_fee_power_max, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    const Q: u128 = 1 << 64;
    /// How far below the brute-force best the search may land on a range where rounding noise (a unit per floor or ceiling,
    /// through hop prices between 1/2 and 2) is as large as the signal: measured over 5,000 such cycles (max 4, exact in 74 %),
    /// not assumed (tests/test_wave27_rust_solana_amm.py).
    const SEARCH_NOISE: i128 = 4;

    fn u(hi: u128, lo: u128) -> U256 {
        U256 { hi, lo }
    }

    /// n == q * d + r with r < d, checked in 256 bits.
    fn exact_division(n: U256, d: U256, q: U256, r: U256) -> bool {
        let qd = d.checked_mul_u128(q.lo).filter(|_| q.hi == 0).or_else(|| (d.hi == 0).then(|| q.checked_mul_u128(d.lo)).flatten());
        r < d && qd.and_then(|v| v.checked_add(r)) == Some(n)
    }

    // ------------------------------------------------------------------------------------------- arithmetic
    #[test]
    fn wide_arithmetic_golden() {
        assert_eq!(U256::mul(u128::MAX, u128::MAX), u(u128::MAX - 1, 1));
        assert_eq!(U256::mul(Q, Q), u(1, 0));
        assert_eq!(div_wide(0, 100, 7), (14, 2));
        assert_eq!(div_wide(1, 0, 2), (1 << 127, 0));
        assert_eq!(div_wide(u128::MAX - 1, u128::MAX, u128::MAX), (u128::MAX, u128::MAX - 1));
        assert_eq!(mul_div_floor(u128::MAX, u128::MAX, u128::MAX), Some(u128::MAX));
        assert_eq!(mul_div_ceil(u128::MAX, u128::MAX, u128::MAX), Some(u128::MAX));
        assert_eq!(mul_div_floor(u128::MAX, 2, 1), None);
        assert_eq!(mul_div_floor(7, 3, 0), None);
        assert_eq!(mul_div_floor(10, 10, 3), Some(33));
        assert_eq!(mul_div_ceil(10, 10, 3), Some(34));
        assert_eq!(mul_div_ceil(u128::MAX, 1, 1), Some(u128::MAX));
        assert_eq!(mul_div_ceil(u128::MAX, 3, 2), None);
        assert_eq!(isqrt(u(1, 0)), Q);
        assert_eq!(isqrt(u(0, 99)), 9);
        assert_eq!(isqrt(u(u128::MAX, u128::MAX)), u128::MAX);
        assert_eq!(div_rem(u(5, 0), U256::ZERO), None);
        assert_eq!(div_rem(u(1, 0), u(1, 0)), Some((U256::ONE, U256::ZERO)));
        assert_eq!(div_rem(u(u128::MAX, u128::MAX), u(1, 0)), Some((u(0, u128::MAX), u(0, u128::MAX))));
        assert_eq!(ceil_div(0, 7), 0);
        assert_eq!(ceil_div(u128::MAX, 2), (u128::MAX >> 1) + 1);
    }

    fn u256() -> impl Strategy<Value = U256> {
        (any::<u128>(), any::<u128>(), 0u32..256).prop_map(|(hi, lo, shift)| u(hi, lo).shr(shift))
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(3000))]

        #[test]
        fn div_rem_is_exact(n in u256(), d in u256()) {
            prop_assume!(d != U256::ZERO);
            let (q, r) = div_rem(n, d).unwrap();
            prop_assert!(exact_division(n, d, q, r), "{n:?} / {d:?} = {q:?} rem {r:?}");
        }

        #[test]
        fn mul_div_brackets_the_true_quotient(a in any::<u128>(), b in any::<u128>(), shift in 0u32..128, d0 in 1u128..u128::MAX) {
            let d = (d0 >> shift).max(1);
            let p = U256::mul(a, b);
            match mul_div_floor(a, b, d) {
                Some(q) => {
                    let qd = U256::mul(q, d);
                    prop_assert!(qd <= p && p.checked_sub(qd).unwrap() < U256::from_u128(d));
                    let c = mul_div_ceil(a, b, d);
                    if qd == p { prop_assert_eq!(c, Some(q)) } else { prop_assert_eq!(c, q.checked_add(1)) }
                }
                None => prop_assert!(p >= U256::shl64(d).checked_shl(64).unwrap()),
            }
        }

        #[test]
        fn isqrt_is_the_floor(n in u256()) {
            let r = isqrt(n);
            prop_assert!(U256::mul(r, r) <= n);
            if r < u128::MAX {
                prop_assert!(U256::mul(r + 1, r + 1) > n);
            }
        }

        #[test]
        fn transfer_fee_is_capped_ceiling_and_never_shrinks_the_net(a in any::<u64>(), bps in 0u16..=10_000, cap in any::<u64>()) {
            let t = TransferFee { bps, max_fee: cap };
            let f = t.fee(a);
            prop_assert!(f <= a && f <= cap);
            if bps > 0 && a > 0 && cap > 0 {
                prop_assert!(f >= 1);
                prop_assert!(f == cap || f as u128 * 10_000 >= a as u128 * bps as u128);
            }
            if a < u64::MAX {
                prop_assert!(a + 1 - t.fee(a + 1) >= a - f);
            }
        }
    }

    // ------------------------------------------------------------------------------------------- constant product
    fn cp(ri: u64, ro: u64, num: u64, den: u64) -> CpmmPool {
        CpmmPool { reserve_in: ri, reserve_out: ro, fee_num: num, fee_den: den, fee_on_output: false, transfer_in: TransferFee::NONE, transfer_out: TransferFee::NONE }
    }

    #[test]
    fn cpmm_golden_vectors() {
        // fee ceil(1000 * 30 / 10000) = 3; out floor(10000 * 997 / 10997) = 906
        assert_eq!(cpmm_quote(&cp(10_000, 10_000, 30, 10_000), 1_000), Ok(CpmmQuote { amount_in_pool: 1_000, fee: 3, amount_out: 906, amount_out_net: 906 }));
        assert_eq!(swap_cpmm(1_000, 10_000, 10_000, 30, 10_000), Ok(906));
        // PumpSwap's sell side: gross floor(10000 * 1000 / 11000) = 909, fee ceil(909 * 30 / 10000) = 3
        let mut p = cp(10_000, 10_000, 30, 10_000);
        p.fee_on_output = true;
        assert_eq!(cpmm_quote(&p, 1_000), Ok(CpmmQuote { amount_in_pool: 1_000, fee: 3, amount_out: 906, amount_out_net: 906 }));
        // Token-2022 in: min(ceil(1000 * 100 / 10000), 5) = 5; out: ceil(902 * 100 / 10000) = 10
        let mut p = cp(10_000, 10_000, 30, 10_000);
        p.transfer_in = TransferFee { bps: 100, max_fee: 5 };
        p.transfer_out = TransferFee { bps: 100, max_fee: 1_000 };
        assert_eq!(cpmm_quote(&p, 1_000), Ok(CpmmQuote { amount_in_pool: 995, fee: 3, amount_out: 902, amount_out_net: 892 }));
        assert_eq!(cpmm_quote(&cp(10_000, 10_000, 30, 10_000), 0).unwrap().amount_out, 0);
        // the largest reserves and input cannot overflow
        assert!(cpmm_quote(&cp(u64::MAX, u64::MAX, 1, 2), u64::MAX).is_ok());
    }

    #[test]
    fn cpmm_refuses_what_it_cannot_price() {
        assert_eq!(swap_cpmm(1, 0, 10, 0, 1), Err(AmmError::ZeroLiquidity));
        assert_eq!(swap_cpmm(1, 10, 0, 0, 1), Err(AmmError::ZeroLiquidity));
        assert!(swap_cpmm(1, 10, 10, 0, 0).is_err());
        assert!(swap_cpmm(1, 10, 10, 5, 5).is_err());
        let mut p = cp(10, 10, 0, 1);
        p.transfer_out.bps = 10_001;
        assert!(cpmm_quote(&p, 1).is_err());
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(2000))]

        // Conservation and monotonicity: the pool never pays out its whole reserve, k never falls, more in never gives less out,
        // and the fee is the exact rate rounded up.
        #[test]
        fn cpmm_conserves_and_is_monotone(ri in 1u64.., ro in 1u64.., x in any::<u64>(), dx in 0u64..1_000_000, num in 0u64..1_000, den in 1_000u64..1_000_000, on_out in any::<bool>()) {
            let mut p = cp(ri, ro, num, den);
            p.fee_on_output = on_out;
            let a = cpmm_quote(&p, x).unwrap();
            prop_assert!(a.amount_out < ro);
            if !on_out {
                prop_assert!(a.fee as u128 * den as u128 >= x as u128 * num as u128 && a.fee <= x);
                let k0 = U256::mul(ri as u128, ro as u128);
                let k1 = U256::mul(ri as u128 + (x - a.fee) as u128, (ro - a.amount_out) as u128);
                prop_assert!(k1 >= k0);
            }
            let b = cpmm_quote(&p, x.saturating_add(dx)).unwrap();
            prop_assert!(b.amount_out >= a.amount_out);
        }
    }

    // ------------------------------------------------------------------------------------------- concentrated liquidity
    fn cl(s: u128, l: u128, ticks: &[(u128, i128)], a_to_b: bool, fee: u32, limit: u128) -> ClmmPool {
        ClmmPool {
            sqrt_price_x64: s,
            liquidity: l,
            ticks: ticks.iter().map(|&(p, n)| Tick { sqrt_price_x64: p, liquidity_net: n }).collect(),
            a_to_b,
            fee_ppm: fee,
            sqrt_price_limit_x64: limit,
            segment_fee_ppm: vec![],
            transfer_in: TransferFee::NONE,
            transfer_out: TransferFee::NONE,
        }
    }

    #[test]
    fn clmm_golden_vectors() {
        // price 1, L = 2^64: buying A with 1000 B moves sqrt price up by exactly 1000 units and pays floor(1000 * 2^64 / (2^64 + 1000))
        let q = clmm_quote(&cl(Q, Q, &[], false, 0, MAX_SQRT_PRICE_X64), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.sqrt_price_end_x64, q.exhausted), (1_000, 0, 999, Q + 1_000, false));
        // selling A: the price rounds up (the pool keeps the remainder), the input needed rounds up to all of it
        let q = clmm_quote(&cl(Q, Q, &[], true, 0, MIN_SQRT_PRICE_X64), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.sqrt_price_end_x64), (1_000, 0, 999, Q - 999));
        // a 0.3 % fee: 997 swaps, 3 is fee
        let q = clmm_quote(&cl(Q, Q, &[], false, 3_000, MAX_SQRT_PRICE_X64), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.sqrt_price_end_x64), (1_000, 3, 996, Q + 997));
        // crossing a tick that doubles the liquidity half way
        let q = clmm_quote(&cl(Q, Q, &[(Q + 500, Q as i128)], false, 0, MAX_SQRT_PRICE_X64), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.amount_out, q.sqrt_price_end_x64, q.liquidity_end, q.ticks_crossed), (1_000, 998, Q + 750, 2 * Q, 1));
        // a tick at the current price leads a falling list and is crossed first, at no cost
        let q = clmm_quote(&cl(Q, 2 * Q, &[(Q, Q as i128)], true, 0, MIN_SQRT_PRICE_X64), 1_000).unwrap();
        assert_eq!((q.ticks_crossed, q.liquidity_end, q.amount_out), (1, Q, 999));
        // zero in, nothing out (and nothing crossed)
        let q = clmm_quote(&cl(Q, Q, &[(Q, 1)], true, 0, MIN_SQRT_PRICE_X64), 0).unwrap();
        assert_eq!((q.amount_out, q.ticks_crossed, q.exhausted), (0, 0, false));
    }

    #[test]
    fn clmm_crosses_a_stretch_with_no_liquidity_for_free() {
        // Review finding: a gap with no liquidity before another tick was refused; the venue moves through it for nothing.
        // Buying A: 100 B reaches Q + 100 (99 out), the gap to Q + 200 costs nothing, the last 900 B swap from there.
        let gap_up = cl(Q, Q, &[(Q + 100, -(Q as i128)), (Q + 200, Q as i128)], false, 0, MAX_SQRT_PRICE_X64);
        let q = clmm_quote(&gap_up, 1_000).unwrap();
        let tail = clmm_quote(&cl(Q + 200, Q, &[], false, 0, MAX_SQRT_PRICE_X64), 900).unwrap();
        assert_eq!((q.amount_in_used, q.ticks_crossed, q.liquidity_end, q.sqrt_price_end_x64, q.exhausted), (1_000, 2, Q, Q + 1_100, false));
        assert_eq!(q.amount_out, 99 + tail.amount_out);
        // Selling A, the same gap the other way
        let gap_down = cl(Q, Q, &[(Q - 100, Q as i128), (Q - 200, -(Q as i128))], true, 0, MIN_SQRT_PRICE_X64);
        let q = clmm_quote(&gap_down, 1_000).unwrap();
        let first = clmm_quote(&cl(Q, Q, &[(Q - 100, 0)], true, 0, Q - 100), 1_000).unwrap();
        let tail = clmm_quote(&cl(Q - 200, Q, &[], true, 0, MIN_SQRT_PRICE_X64), 1_000 - first.amount_in_used).unwrap();
        assert_eq!((q.ticks_crossed, q.liquidity_end, q.exhausted), (2, Q, false));
        assert_eq!((q.amount_out, q.sqrt_price_end_x64), (first.amount_out + tail.amount_out, tail.sqrt_price_end_x64));
        // Starting inside a gap with a tick ahead is the same swap as starting at that tick
        for (a_to_b, t, limit) in [(false, Q + 100, MAX_SQRT_PRICE_X64), (true, Q - 100, MIN_SQRT_PRICE_X64)] {
            let from_gap = clmm_quote(&cl(Q, 0, &[(t, if a_to_b { -(Q as i128) } else { Q as i128 })], a_to_b, 3_000, limit), 5_000).unwrap();
            let from_tick = clmm_quote(&cl(t, Q, &[], a_to_b, 3_000, limit), 5_000).unwrap();
            assert_eq!((from_gap.amount_out, from_gap.fee, from_gap.sqrt_price_end_x64), (from_tick.amount_out, from_tick.fee, from_tick.sqrt_price_end_x64));
            assert_eq!((from_gap.ticks_crossed, from_gap.liquidity_end), (1, Q));
        }
        // a gap that ends at the limit tick: crossed for free and reported as the end of the band
        let q = clmm_quote(&cl(Q, 0, &[(Q + 100, 5)], false, 0, Q + 100), 1_000).unwrap();
        assert_eq!((q.amount_out, q.amount_in_used, q.exhausted, q.liquidity_end), (0, 0, true, 5));
        // no tick left before the limit: an empty tail is still refused, as is a tick past the limit
        assert_eq!(clmm_quote(&cl(Q, 0, &[(Q + 200, 5)], false, 0, Q + 100), 1), Err(AmmError::ZeroLiquidity));
        assert_eq!(clmm_quote(&cl(Q, Q, &[(Q + 10, -(Q as i128))], false, 0, MAX_SQRT_PRICE_X64), 1_000), Err(AmmError::ZeroLiquidity));
    }

    #[test]
    fn clmm_band_exhaustion_is_reported_not_extrapolated() {
        // the limit sits 100 units up: at most delta_b(Q, Q + 100) = 100 B can go in
        let q = clmm_quote(&cl(Q, Q, &[], false, 0, Q + 100), 1_000).unwrap();
        assert!(q.exhausted);
        assert_eq!((q.amount_in_used, q.sqrt_price_end_x64, q.amount_out), (100, Q + 100, 99));
        // a tick exactly at the limit is crossed, and the quote stops there
        let q = clmm_quote(&cl(Q, Q, &[(Q + 100, 5)], false, 0, Q + 100), 1_000).unwrap();
        assert!(q.exhausted && q.ticks_crossed == 1 && q.liquidity_end == Q + 5);
    }

    #[test]
    fn clmm_refuses_what_it_cannot_price() {
        let ok = cl(Q, Q, &[(Q + 10, 1)], false, 0, MAX_SQRT_PRICE_X64);
        assert!(clmm_quote(&ok, 1).is_ok());
        for bad in [
            cl(MIN_SQRT_PRICE_X64 - 1, Q, &[], false, 0, Q),                       // price out of range
            cl(Q, Q, &[], false, 0, Q),                                             // limit not beyond the price
            cl(Q, Q, &[], true, 0, Q + 1),                                          // limit on the wrong side
            cl(Q, Q, &[], false, 0, MAX_SQRT_PRICE_X64 + 1),                        // limit out of range
            cl(Q, Q, &[], false, 1_000_000, MAX_SQRT_PRICE_X64),                    // a 100 % fee
            cl(Q, Q, &[(Q, 1)], false, 0, MAX_SQRT_PRICE_X64),                      // a rising list cannot start at the price
            cl(Q, Q, &[(Q + 10, 1), (Q + 10, 1)], false, 0, MAX_SQRT_PRICE_X64),    // not strictly ordered
            cl(Q, Q, &[(Q - 10, 1), (Q - 5, 1)], true, 0, MIN_SQRT_PRICE_X64),      // a falling list that rises
            cl(Q, Q, &[(Q + 10, 1)], true, 0, MIN_SQRT_PRICE_X64),                  // a tick on the wrong side
        ] {
            assert!(matches!(clmm_quote(&bad, 1), Err(AmmError::Invalid(_))), "{bad:?}");
        }
        let mut seg = ok.clone();
        seg.segment_fee_ppm = vec![0];
        assert!(clmm_quote(&seg, 1).is_err());
        seg.segment_fee_ppm = vec![0, 1_000_000];
        assert!(clmm_quote(&seg, 1).is_err());
        let mut many = ok.clone();
        many.ticks = (1..=MAX_TICKS as u128 + 1).map(|k| Tick { sqrt_price_x64: Q + k, liquidity_net: 0 }).collect();
        assert!(clmm_quote(&many, 1).is_err());
        // no liquidity where input remains; a crossing that drives liquidity negative
        assert_eq!(clmm_quote(&cl(Q, 0, &[], false, 0, MAX_SQRT_PRICE_X64), 1), Err(AmmError::ZeroLiquidity));
        assert_eq!(clmm_quote(&cl(Q, 0, &[], true, 0, MIN_SQRT_PRICE_X64), 1), Err(AmmError::ZeroLiquidity));
        assert_eq!(clmm_quote(&cl(Q, Q, &[(Q + 10, -(Q as i128) - 1)], false, 0, MAX_SQRT_PRICE_X64), 1_000), Err(AmmError::LiquidityOutOfRange));
        assert_eq!(clmm_quote(&cl(Q, Q, &[(Q + 10, -(Q as i128))], false, 0, MAX_SQRT_PRICE_X64), 1_000), Err(AmmError::ZeroLiquidity));
        // at the top of the range a unit of sqrt price costs one unit of A even at u128::MAX liquidity, so the crossing is reached
        // and adding the tick's liquidity would pass u128
        let top = cl(MAX_SQRT_PRICE_X64, u128::MAX, &[(MAX_SQRT_PRICE_X64 - 1, -1)], true, 0, MIN_SQRT_PRICE_X64);
        assert_eq!(clmm_quote(&top, 1_000), Err(AmmError::LiquidityOutOfRange));
    }

    #[test]
    fn clmm_extremes_never_panic() {
        for l in [1, 2, Q - 1, Q, u128::MAX >> 1, u128::MAX] {
            for s in [MIN_SQRT_PRICE_X64, MIN_SQRT_PRICE_X64 + 1, Q, MAX_SQRT_PRICE_X64 - 1, MAX_SQRT_PRICE_X64] {
                for amount in [1, 1_000, u64::MAX] {
                    for fee in [0, 1, 999_999] {
                        if s > MIN_SQRT_PRICE_X64 {
                            let _ = clmm_quote(&cl(s, l, &[], true, fee, MIN_SQRT_PRICE_X64), amount);
                        }
                        if s < MAX_SQRT_PRICE_X64 {
                            let _ = clmm_quote(&cl(s, l, &[], false, fee, MAX_SQRT_PRICE_X64), amount);
                        }
                    }
                }
            }
        }
    }

    fn clmm_strategy() -> impl Strategy<Value = (ClmmPool, u64, u64)> {
        (any::<bool>(), 1u128 << 40..1u128 << 90, 1u128..1u128 << 80, proptest::collection::vec((1u128..1u128 << 50, -(1i128 << 60)..1i128 << 60), 0..8), 0u32..20_000,
         1u128..1u128 << 70, any::<u64>(), 0u64..1_000_000)
            .prop_map(|(a_to_b, s, l, steps, fee, span, x, dx)| {
                let mut ticks = vec![];
                let mut p = s;
                for (gap, net) in steps {
                    p = if a_to_b { p.saturating_sub(gap).max(MIN_SQRT_PRICE_X64) } else { (p + gap).min(MAX_SQRT_PRICE_X64) };
                    if ticks.last().map_or(true, |t: &Tick| t.sqrt_price_x64 != p) {
                        ticks.push(Tick { sqrt_price_x64: p, liquidity_net: net });
                    }
                }
                let limit = if a_to_b { s.saturating_sub(span).max(MIN_SQRT_PRICE_X64) } else { (s + span).min(MAX_SQRT_PRICE_X64) };
                let mut pool = cl(s, l, &[], a_to_b, fee, limit);
                pool.ticks = ticks;
                (pool, x >> (x % 50), dx)
            })
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(1500))]

        // Conservation: what goes in is what the pool used plus nothing; the fee is part of the input; the price moves only in the
        // swap's direction and never past the limit; a quote that is not exhausted used all of its input; an exhausted one ends at
        // the limit; the fee is at least the exact rate.
        #[test]
        fn clmm_conserves_and_respects_the_band((pool, x, _dx) in clmm_strategy()) {
            prop_assume!(clmm_check(&pool).is_ok());
            if let Ok(q) = clmm_quote(&pool, x) {
                prop_assert!(q.amount_in_used <= q.amount_in_pool && q.fee <= q.amount_in_used);
                prop_assert_eq!(q.exhausted, q.amount_in_used < q.amount_in_pool);
                if q.exhausted { prop_assert_eq!(q.sqrt_price_end_x64, pool.sqrt_price_limit_x64) }
                if pool.a_to_b {
                    prop_assert!(pool.sqrt_price_limit_x64 <= q.sqrt_price_end_x64 && q.sqrt_price_end_x64 <= pool.sqrt_price_x64);
                } else {
                    prop_assert!(pool.sqrt_price_x64 <= q.sqrt_price_end_x64 && q.sqrt_price_end_x64 <= pool.sqrt_price_limit_x64);
                }
                prop_assert!(q.fee as u128 * (1_000_000 - pool.fee_ppm as u128) >= (q.amount_in_used - q.fee) as u128 * pool.fee_ppm as u128);
                prop_assert!(q.ticks_crossed as usize <= pool.ticks.len());
            }
        }

        // Monotonicity, and band exhaustion: more in never gives less out; once the band is spent, more in changes nothing.
        #[test]
        fn clmm_is_monotone_and_exhaustion_is_final((pool, x, dx) in clmm_strategy()) {
            prop_assume!(clmm_check(&pool).is_ok());
            if let (Ok(a), Ok(b)) = (clmm_quote(&pool, x), clmm_quote(&pool, x.saturating_add(dx))) {
                prop_assert!(b.amount_out >= a.amount_out, "{} then {}", a.amount_out, b.amount_out);
                if a.exhausted {
                    prop_assert!(b.exhausted);
                    prop_assert_eq!((a.amount_in_used, a.amount_out, a.sqrt_price_end_x64, a.liquidity_end), (b.amount_in_used, b.amount_out, b.sqrt_price_end_x64, b.liquidity_end));
                }
            }
        }

        // Zero overflow: any input at all is a quote or a refusal, never a panic.
        #[test]
        fn clmm_never_panics(s in any::<u128>(), l in any::<u128>(), t in any::<u128>(), net in any::<i128>(), limit in any::<u128>(), fee in any::<u32>(), x in any::<u64>(), a_to_b in any::<bool>()) {
            let _ = clmm_quote(&cl(s, l, &[(t, net)], a_to_b, fee, limit), x);
        }
    }

    // ------------------------------------------------------------------------------------------- DLMM
    fn params(base_factor: u16, control: u32) -> DlmmFeeParams {
        DlmmFeeParams {
            base_factor,
            base_fee_power_factor: 0,
            filter_period: 30,
            decay_period: 600,
            reduction_factor: 5_000,
            variable_fee_control: control,
            max_volatility_accumulator: 350_000,
            volatility_accumulator: 0,
            volatility_reference: 0,
            index_reference: 0,
            last_update_timestamp: 1_000,
        }
    }

    fn dl(active: i32, bins: &[(i32, u128, u64, u64)], swap_for_y: bool, p: DlmmFeeParams, clock: i64) -> DlmmPool {
        DlmmPool {
            active_id: active,
            bin_step: 1,
            bins: bins.iter().map(|&(i, px, x, y)| Bin { bin_id: i, price_x64: px, reserve_x: x, reserve_y: y }).collect(),
            swap_for_y,
            clock_unix_ts: clock,
            params: p,
            transfer_in: TransferFee::NONE,
            transfer_out: TransferFee::NONE,
        }
    }

    #[test]
    fn dlmm_base_fee_power_scales_and_caps_the_fee() {
        let mut pool = dl(0, &[(0, Q, 0, 2_000_000)], true, params(1_000, 0), 1_000);
        pool.bin_step = 20;
        for (power, fee) in [(0, 200), (1, 2_000), (2, 20_000), (9, 100_000)] {
            pool.params.base_fee_power_factor = power;
            let quote = dlmm_quote(&pool, 1_000_000).unwrap();
            assert_eq!((quote.fee, quote.amount_out_net), (fee, 1_000_000 - fee));
        }
        // One bin away, va = 10,000. Only the base fee scales with the power.
        pool.active_id = 1;
        pool.params.index_reference = 1;
        pool.params.variable_fee_control = 100_000;
        pool.params.base_fee_power_factor = 1;
        assert_eq!(dlmm_quote(&pool, 1_000_000).unwrap().fee, 2_040);
    }

    #[test]
    fn dlmm_refuses_invalid_power_and_overflow() {
        let mut pool = dl(0, &[], true, params(1_000, 0), 1_000);
        for power in [10, 39, u8::MAX] {
            pool.params.base_fee_power_factor = power;
            assert!(matches!(dlmm_quote(&pool, 0), Err(AmmError::Invalid(_))));
        }
        assert!(u8::try_from(-1_i32).is_err());
        assert!(u8::try_from(256_u16).is_err());
        assert_eq!(dlmm_fee_rate(1, 1, u128::MAX, 1), Err(AmmError::Overflow));

        pool.params.base_fee_power_factor = 1;
        pool.bins.push(Bin { bin_id: 0, price_x64: Q, reserve_x: 0, reserve_y: u64::MAX });
        assert_eq!(dlmm_quote(&pool, 1), Err(AmmError::Overflow));
    }

    #[test]
    fn dlmm_golden_vectors() {
        // base fee 10000 * 1 * 10 = 100000 / 10^9 (one basis point). Partial bin: fee ceil(100 * 10^5 / 10^9) = 1, out 99.
        let q = dlmm_quote(&dl(0, &[(0, Q, 0, 1_000)], true, params(10_000, 0), 1_000), 100).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.bins_used, q.exhausted, q.active_id_end), (100, 1, 99, 1, false, 0));
        // Whole bin: max_in 1000, max fee ceil(1000 * 10^5 / (10^9 - 10^5)) = 1, so 1001 empties it; the rest finds no bin
        let q = dlmm_quote(&dl(0, &[(0, Q, 0, 1_000)], true, params(10_000, 0), 1_000), 2_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.exhausted), (1_001, 1, 1_000, true));
        // into the next bin down at half the price: 999 left, fee 1, 998 at 0.5 is 499
        let q = dlmm_quote(&dl(0, &[(0, Q, 0, 1_000), (-1, Q / 2, 0, 1_000)], true, params(10_000, 0), 1_000), 2_000).unwrap();
        assert_eq!((q.amount_in_used, q.amount_out, q.bins_used, q.active_id_end, q.exhausted), (2_000, 1_499, 2, -1, false));
        // buying X with Y walks up: max_in ceil(1000 * 2) = 2000
        let q = dlmm_quote(&dl(0, &[(0, 2 * Q, 1_000, 0)], false, params(0, 0), 1_000), 1_000).unwrap();
        assert_eq!((q.amount_out, q.fee), (500, 0));
        // an empty bin on the out side is walked past
        let q = dlmm_quote(&dl(0, &[(0, Q, 1_000, 0), (-1, Q / 2, 0, 100)], true, params(0, 0), 1_000), 50).unwrap();
        assert_eq!((q.amount_out, q.bins_used, q.active_id_end), (25, 1, -1));
    }

    #[test]
    fn dlmm_variable_fee_follows_the_given_clock() {
        // the reference moves to the active bin only once the filter period has passed; until then a bin 3 away carries
        // va = 3 * 10000 and the variable fee ceil(40000 * (30000 * 1)^2 / 10^11) = 360 on top of the base 100000
        let mut p = params(10_000, 40_000);
        p.index_reference = 3;
        let bins = [(0, Q, 0, 1_000_000)];
        let early = dlmm_quote(&dl(0, &bins, true, p, 1_029), 1_000_000).unwrap();
        assert_eq!(early.volatility_accumulator_end, 30_000);
        assert_eq!(dlmm_fee_rate(30_000, 1, 100_000, 40_000), Ok(100_360));
        assert_eq!(dlmm_fee_rate(30_000, 10, 1_000_000, 40_000), Ok(1_000_000 + 36_000));
        assert_eq!(early.fee, 101);
        // past the filter period the reference resets to the active bin: no variable fee for the active bin itself
        let late = dlmm_quote(&dl(0, &bins, true, p, 1_030), 1_000_000).unwrap();
        assert_eq!((late.volatility_accumulator_end, late.fee), (0, 100));
        // inside the filter period the answer does not depend on the clock at all
        for clock in 1_000..1_030 {
            assert_eq!(dlmm_quote(&dl(0, &bins, true, p, clock), 1_000_000), Ok(early));
        }
        // a clock before the last update is refused, never read as "no time passed"
        assert!(matches!(dlmm_quote(&dl(0, &bins, true, p, 999), 1), Err(AmmError::Invalid(_))));
        assert!(dlmm_quote(&dl(0, &bins, true, DlmmFeeParams { last_update_timestamp: i64::MIN, ..p }, i64::MAX), 1).is_err());
        // decay: inside the decay period the reference is va * reduction / 10^4; after it, zero
        let mut d = p;
        d.volatility_accumulator = 20_000;
        let decayed = dlmm_quote(&dl(-2, &[(-2, Q, 0, 1_000)], true, d, 1_100), 10).unwrap();
        assert_eq!(decayed.volatility_accumulator_end, 10_000);
        let reset = dlmm_quote(&dl(-2, &[(-2, Q, 0, 1_000)], true, d, 1_600), 10).unwrap();
        assert_eq!(reset.volatility_accumulator_end, 0);
        // the accumulator is capped, and the total fee at 10 %
        d.max_volatility_accumulator = 5_000;
        assert_eq!(dlmm_quote(&dl(0, &bins, true, d, 1_000), 10).unwrap().volatility_accumulator_end, 5_000);
        assert_eq!(dlmm_fee_rate(u32::MAX, u16::MAX, DLMM_MAX_FEE_RATE, u32::MAX), Ok(DLMM_MAX_FEE_RATE));
    }

    #[test]
    fn dlmm_refuses_bins_out_of_order_and_bad_parameters() {
        let p = params(0, 0);
        for (bins, swap_for_y) in [
            (vec![(1, Q, 0, 1)], true),                        // above the active bin when walking down
            (vec![(-1, Q, 1, 0)], false),                      // below it when walking up
            (vec![(0, Q, 0, 1), (0, Q / 2, 0, 1)], true),      // repeated id
            (vec![(0, Q, 0, 1), (1, Q * 2, 0, 1)], true),      // the wrong way
            (vec![(0, Q, 0, 1), (-1, Q, 0, 1)], true),         // price not falling with the id
            (vec![(0, Q, 1, 0), (1, Q / 2, 1, 0)], false),     // price not rising with the id
            (vec![(0, 0, 0, 1)], true),                        // a zero price
        ] {
            assert!(matches!(dlmm_quote(&dl(0, &bins, swap_for_y, p, 1_000), 1), Err(AmmError::Invalid(_))), "{bins:?}");
        }
        let mut z = dl(0, &[(0, Q, 0, 1)], true, p, 1_000);
        z.bin_step = 0;
        assert!(dlmm_quote(&z, 1).is_err());
        assert!(dlmm_quote(&dl(0, &[], true, DlmmFeeParams { reduction_factor: 10_001, ..p }, 1_000), 1).is_err());
        assert!(dlmm_quote(&dl(0, &[], true, DlmmFeeParams { volatility_accumulator: u32::MAX, reduction_factor: 2, ..p }, 1_100), 1).is_err());
        // a bin whose price makes its capacity overflow a u64 is a refusal, as on chain
        assert_eq!(dlmm_quote(&dl(0, &[(0, 1, 0, u64::MAX)], true, p, 1_000), 1), Err(AmmError::Overflow));
        // no bins: nothing out, all of it left
        let q = dlmm_quote(&dl(7, &[], true, p, 1_000), 5).unwrap();
        assert_eq!((q.amount_out, q.exhausted, q.active_id_end), (0, true, 7));
    }

    fn dlmm_strategy() -> impl Strategy<Value = (DlmmPool, u64, u64)> {
        (any::<bool>(), -1_000i32..1_000, proptest::collection::vec((1i32..4, 0u64..1u64 << 40, 0u64..1u64 << 40), 0..10), 1u16..200, 0u16..20_000,
         0u32..100_000, -20i32..20, 0i64..2_000, any::<u64>(), 0u64..1_000_000)
            .prop_map(|(swap_for_y, active, steps, bin_step, base_factor, control, ir, dt, x, dx)| {
                let mut bins = vec![];
                let (mut id, mut px) = (active, Q << 2);
                for (gap, rx, ry) in steps {
                    bins.push(Bin { bin_id: id, price_x64: px, reserve_x: rx, reserve_y: ry });
                    id = if swap_for_y { id - gap } else { id + gap };
                    px = if swap_for_y { px * 9 / 10 } else { px * 11 / 10 };
                }
                let mut p = params(base_factor, control);
                p.index_reference = active + ir;
                p.volatility_accumulator = 40_000;
                let mut pool = dl(active, &[], swap_for_y, p, 1_000 + dt);
                pool.bin_step = bin_step;
                pool.bins = bins;
                (pool, x >> (x % 50), dx)
            })
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(1500))]

        // Conservation, fee ceiling, exhaustion: the pool never pays more than the bins hold (all of them when exhausted), the fee
        // is part of the input, and at a constant rate it is at least the exact rate.
        #[test]
        fn dlmm_conserves_and_exhausts_cleanly((pool, x, _dx) in dlmm_strategy()) {
            let q = dlmm_quote(&pool, x).unwrap();
            let held: u128 = pool.bins.iter().map(|b| if pool.swap_for_y { b.reserve_y } else { b.reserve_x } as u128).sum();
            prop_assert!(q.amount_out as u128 <= held && q.fee <= q.amount_in_used && q.amount_in_used <= q.amount_in_pool);
            prop_assert_eq!(q.exhausted, q.amount_in_used < q.amount_in_pool);
            if q.exhausted { prop_assert_eq!(q.amount_out as u128, held) }
            if pool.params.variable_fee_control == 0 {
                let rate = dlmm_fee_rate(0, pool.bin_step, dlmm_ready(&pool).unwrap().base_fee_rate, 0).unwrap();
                prop_assert!(q.fee as u128 * DLMM_FEE_PRECISION >= q.amount_in_used as u128 * rate);
            }
        }

        // Monotonicity in the input, and the bins are walked strictly in the swap's direction (a reversed list is refused).
        #[test]
        fn dlmm_is_monotone_and_directional((pool, x, dx) in dlmm_strategy()) {
            let a = dlmm_quote(&pool, x).unwrap();
            let b = dlmm_quote(&pool, x.saturating_add(dx)).unwrap();
            prop_assert!(b.amount_out >= a.amount_out);
            if pool.bins.len() >= 2 {
                let mut rev = pool.clone();
                rev.bins.reverse();
                prop_assert!(dlmm_quote(&rev, x).is_err());
                let mut flipped = pool.clone();
                flipped.swap_for_y = !pool.swap_for_y;
                prop_assert!(dlmm_quote(&flipped, x).is_err());
            }
        }
    }

    // ------------------------------------------------------------------------------------------- cycles
    #[test]
    fn prescreen_golden_vectors() {
        // 1.01 * 0.9975 * 0.9975 > 1; 1 * 0.997 * 0.997 < 1; exactly one is not above one
        let (ok, prod) = cycle_fee_prescreen(&[(Q + Q / 100, 25, 10_000), (Q, 25, 10_000)]).unwrap();
        assert!(ok && prod > Q);
        assert_eq!(cycle_fee_prescreen(&[(Q, 30, 10_000), (Q, 30, 10_000)]).unwrap().0, false);
        assert_eq!(cycle_fee_prescreen(&[(Q, 0, 1), (Q, 0, 1)]), Ok((false, Q)));
        assert_eq!(cycle_fee_prescreen(&[(Q + 1, 0, 1), (Q, 0, 1)]), Ok((true, Q + 1)));
        for bad in [vec![(Q, 0, 1)], vec![(Q, 0, 1); 5], vec![(0, 0, 1), (Q, 0, 1)], vec![(Q, 1, 1), (Q, 0, 1)], vec![(Q, 0, 0), (Q, 0, 1)]] {
            assert!(matches!(cycle_fee_prescreen(&bad), Err(AmmError::Invalid(_))), "{bad:?}");
        }
        assert_eq!(cycle_fee_prescreen(&[(u128::MAX, 0, 1), (u128::MAX, 0, 1)]), Err(AmmError::Overflow));
    }

    #[test]
    fn flash_fee_is_charged_and_rounded_up() {
        // a cycle that gains a little: with no flash fee the best borrow nets more than with a 9 bp (Kamino-style) fee
        let hops = [Hop::Cpmm(cp(1_000_000_000, 2_000_000_000, 25, 10_000)), Hop::Cpmm(cp(1_000_000_000, 550_000_000, 25, 10_000))];
        let free = optimal_cycle_borrow(&hops, 0, 1, 0, 0, 1_000_000_000).unwrap();
        let paid = optimal_cycle_borrow(&hops, 9, 10_000, 0, 0, 1_000_000_000).unwrap();
        let referred = optimal_cycle_borrow(&hops, 9, 10_000, 2_500, 0, 1_000_000_000).unwrap();
        assert!(free.profit > paid.profit && paid.profit > referred.profit && referred.profit > 0);
        assert_eq!(paid.flash_fee, ceil_div(paid.borrow as u128 * 9, 10_000));
        assert_eq!(paid.profit, paid.amount_out as i128 - paid.borrow as i128 - paid.flash_fee as i128);
        let protocol = ceil_div(referred.borrow as u128 * 9, 10_000);
        assert_eq!(referred.flash_fee, protocol + ceil_div(protocol * 2_500, 10_000));
        // one unit borrowed still pays a whole unit of fee, and a whole unit of referral share
        let one = optimal_cycle_borrow(&hops, 1, 1_000_000, 0, 1, 1).unwrap();
        assert_eq!(one.flash_fee, 1);
        assert_eq!(flash_fee(1, 1, 1_000_000, 1), 2);
        assert_eq!(flash_fee(0, 1, 1, 10_000), 0);
        assert_eq!(flash_fee(u64::MAX, 1, 1, 10_000), 2 * u64::MAX as u128);
        // Kamino's 2^60 fixed point: a 1 bp reserve (flashLoanFeeSf = ceil(2^60 / 10^4)) on 10,001 units is 1.0001, so 2
        assert_eq!(flash_fee(10_001, (1u64 << 60).div_ceil(10_000), 1u64 << 60, 0), 2);
        assert!(optimal_cycle_borrow(&hops, 2, 1, 0, 0, 10).is_err());
        assert!(optimal_cycle_borrow(&hops, 0, 0, 0, 0, 10).is_err());
        assert!(optimal_cycle_borrow(&hops, 0, 1, 10_001, 0, 10).is_err());
        assert!(optimal_cycle_borrow(&hops, 0, 1, 0, 11, 10).is_err());
        assert!(optimal_cycle_borrow(&hops[..1], 0, 1, 0, 0, 10).is_err());
    }

    /// Exact profit at every borrow (the brute force the search is measured against).
    fn brute(hops: &[Hop], ffn: u64, ffd: u64, lo: u64, hi: u64) -> Option<(u64, i128)> {
        let ready: Vec<_> = hops.iter().map(|h| h.ready().unwrap()).collect();
        let mut best: Option<(u64, i128)> = None;
        for x in lo..=hi {
            let mut amount = Some(x);
            for h in &ready {
                amount = amount.and_then(|a| h.out_net(a));
            }
            if let Some(out) = amount {
                let p = out as i128 - x as i128 - ceil_div(x as u128 * ffn as u128, ffd as u128) as i128;
                if best.map_or(true, |(_, bp)| p > bp) {
                    best = Some((x, p));
                }
            }
        }
        best
    }

    #[test]
    fn closed_form_lands_on_the_optimum_of_two_constant_product_hops() {
        let hops = [Hop::Cpmm(cp(1_000_000_000_000, 2_000_000_000_000, 25, 10_000)), Hop::Cpmm(cp(1_000_000_000_000, 550_000_000_000, 25, 10_000))];
        let r = optimal_cycle_borrow(&hops, 9, 10_000, 0, 0, u64::MAX).unwrap();
        let cf = r.closed_form_borrow.unwrap();
        // the continuous optimum is about 15.3e9 (sqrt(Rin Rout / 1.0009) - Rin with Rin = 3.347e11, Rout = 3.664e11), and the
        // exact profit there is within a few units of the search's best
        assert!((15_000_000_000..15_600_000_000).contains(&cf), "{cf}");
        let ready: Vec<_> = hops.iter().map(|h| h.ready().unwrap()).collect();
        let at = |x: u64| ready.iter().try_fold(x, |a, h| h.out_net(a)).unwrap() as i128 - x as i128 - ceil_div(x as u128 * 9, 10_000) as i128;
        assert!(r.profit >= at(cf) && r.profit - at(cf) < 4, "{} vs {}", r.profit, at(cf));
        assert!(r.profit >= at(r.borrow.saturating_sub(1_000_000)) && r.profit >= at(r.borrow + 1_000_000));
        assert!(r.evaluations < 120, "{}", r.evaluations);
        // a cycle with no edge: the best is to borrow nothing
        let flat = [Hop::Cpmm(cp(1_000_000, 1_000_000, 25, 10_000)), Hop::Cpmm(cp(1_000_000, 1_000_000, 25, 10_000))];
        let r = optimal_cycle_borrow(&flat, 9, 10_000, 0, 0, 1_000_000).unwrap();
        assert_eq!((r.borrow, r.profit, r.closed_form_borrow), (0, 0, Some(0)));
        // Token-2022 fees or a CLMM hop: no closed form
        let mut t = cp(1_000_000, 1_000_000, 25, 10_000);
        t.transfer_in.bps = 1;
        assert_eq!(optimal_cycle_borrow(&[Hop::Cpmm(t), flat[1].clone()], 0, 1, 0, 0, 10).unwrap().closed_form_borrow, None);
        // a referral share moves the closed form toward a smaller borrow, as a dearer loan should
        let dear = optimal_cycle_borrow(&hops, 9, 10_000, 10_000, 0, u64::MAX).unwrap();
        assert!(dear.closed_form_borrow.unwrap() < cf);
    }

    /// Review finding: on [0, R] for these R the kept probe drifted out and the search fell into a brute force over millions of
    /// borrows. Every objective shape (rising, falling, peaked, plateau) must narrow in O(log width) prices.
    #[test]
    fn search_narrows_in_logarithmic_prices_on_any_range() {
        let edge = [Hop::Cpmm(cp(1_000_000_000_000, 2_000_000_000_000, 25, 10_000)), Hop::Cpmm(cp(1_000_000_000_000, 550_000_000_000, 25, 10_000))];
        let flat = [Hop::Cpmm(cp(1_000_000, 1_000_000, 25, 10_000)), Hop::Cpmm(cp(1_000_000, 1_000_000, 25, 10_000))];
        let rich = [Hop::Cpmm(cp(1_000, u64::MAX, 0, 1)), Hop::Cpmm(cp(u64::MAX, u64::MAX, 0, 1))];
        // optima deep inside the range, so the search turns both ways for dozens of steps: here the old loop gave up with
        // hundreds to thousands of borrows still to try one by one
        let deep = [Hop::Cpmm(cp(4_000_000_000_000_000_000, 6_000_000_000_000_000_000, 25, 10_000)), Hop::Cpmm(cp(6_000_000_000_000_000_000, 4_800_000_000_000_000_000, 25, 10_000))];
        let deep2 = [Hop::Cpmm(cp(9_000_000_000_000_000_000, 18_000_000_000_000_000_000, 25, 10_000)), Hop::Cpmm(cp(9_000_000_000_000_000_000, 5_000_000_000_000_000_000, 25, 10_000))];
        for r in [8_088_119_724_573_015_171u64, 3_181_180_923_264_648_635, u64::MAX, 1_000_000_000_000, 5, 6, 7, 8, 9, 100] {
            for (lo, hi) in [(0, r), (r / 3, r), (1, r)] {
                for hops in [&edge[..], &flat[..], &rich[..], &deep[..], &deep2[..]] {
                    let out = optimal_cycle_borrow(hops, 9, 10_000, 0, lo, hi).unwrap();
                    assert!(out.evaluations < 200, "{} prices on [{lo}, {hi}]", out.evaluations);
                    assert!((lo..=hi).contains(&out.borrow));
                }
            }
        }
    }

    /// Regression: without clamping step(w) >= w / 2 + 1, widths 6 and 8 collapsed x1 == x2 (step(6) = 3, step(8) = 4),
    /// causing better(&f2, &f1) to be false and discarding the upper half whenever closed_form_borrow was absent.
    #[test]
    fn search_step_clamp_preserves_distinct_probes_and_exact_optima() {
        let step = |w: u64| ((w as u128 * GOLDEN_NUM / GOLDEN_DEN) as u64).max(w / 2 + 1);
        for w in (SEARCH_BRUTE_WIDTH + 1..=1_000).chain([u64::MAX / 2, u64::MAX - 1, u64::MAX]) {
            let s = step(w);
            let (x1, x2) = (w - s, s);
            assert!(0 < x1 && x1 < x2 && x2 < w, "w={w}, x1={x1}, x2={x2}");
            assert!(4 * x1 as u128 >= w as u128 && 4 * x2 as u128 <= 3 * w as u128, "w={w}, x1={x1}, x2={x2}");
        }
        // 2-hop CPMM with Token-2022 transfer_fee_in_bps = 1 (no closed_form_borrow) on hi = 6, 8, 11
        let mut p1 = cp(1_000_000_000_000, 1_000_000_000_000_000, 0, 1);
        p1.transfer_in.bps = 1;
        let transfer_hops = [Hop::Cpmm(p1), Hop::Cpmm(cp(1_000_000_000_000, 1_000_000_000_000, 0, 1))];
        for hi in [6u64, 8, 11] {
            let r = optimal_cycle_borrow(&transfer_hops, 0, 1, 0, 0, hi).unwrap();
            let (bx, bp) = brute(&transfer_hops, 0, 1, 0, hi).unwrap();
            assert_eq!(r.closed_form_borrow, None);
            assert_eq!((bx, r.borrow, r.profit), (hi, hi, bp), "hi={hi}");
        }
        // DLMM -> CPMM on [0, 1_000_000] (no closed_form_borrow): interior peaks that previously hit width 8,
        // and band-exhaustion peaks that previously hit width 6.
        let deep_cpmm = Hop::Cpmm(cp(1_000_000_000_000_000, 1_000_000_000_000_000, 0, 1));
        for peak in [571_411u64, 571_412, 571_415] {
            let hops = [
                Hop::Dlmm(dl(0, &[(0, 2 * Q, 0, 2 * peak), (-1, Q / 1_000, 0, 2_000_000)], true, params(0, 0), 1_000)),
                deep_cpmm.clone(),
            ];
            let r = optimal_cycle_borrow(&hops, 0, 1, 0, 0, 1_000_000).unwrap();
            let (bx, bp) = brute(&hops, 0, 1, peak - 10, peak + 10).unwrap();
            assert_eq!(r.closed_form_borrow, None);
            assert_eq!((bx, r.borrow, r.profit), (peak, peak, bp), "interior peak={peak}");
            assert!(r.evaluations < 80, "{}", r.evaluations);
        }
        for peak in [8u64, 11] {
            let hops = [
                Hop::Dlmm(dl(0, &[(0, 1_000 * Q, 0, 1_000 * peak)], true, params(0, 0), 1_000)),
                deep_cpmm.clone(),
            ];
            let r = optimal_cycle_borrow(&hops, 0, 1, 0, 0, 1_000_000).unwrap();
            let (bx, bp) = brute(&hops, 0, 1, 0, peak + 5).unwrap();
            assert_eq!(r.closed_form_borrow, None);
            assert_eq!((bx, r.borrow, r.profit), (peak, peak, bp), "exhaustion peak={peak}");
            assert!(optimal_cycle_borrow(&hops, 0, 1, 0, peak + 1, peak + 1).is_err());
            assert!(r.evaluations < 80, "{}", r.evaluations);
        }
    }

    #[test]
    fn mixed_cycle_search_finds_the_brute_force_optimum() {
        // CPMM -> CLMM -> DLMM, small enough to price every borrow
        let hops = [
            Hop::Cpmm(cp(1_000_000, 1_200_000, 25, 10_000)),
            Hop::Clmm(cl(Q, Q / 1_000_000, &[(Q - Q / 1_000, 0)], true, 500, MIN_SQRT_PRICE_X64)),
            Hop::Dlmm(dl(0, &[(0, Q, 0, 300_000), (-1, Q - Q / 100, 0, 300_000)], true, params(10_000, 0), 1_000)),
        ];
        let r = optimal_cycle_borrow(&hops, 9, 10_000, 0, 0, 150_000).unwrap();
        let (bx, bp) = brute(&hops, 9, 10_000, 0, 150_000).unwrap();
        assert!(r.profit >= bp - SEARCH_NOISE && r.profit <= bp, "search {} at {}, brute {} at {}", r.profit, r.borrow, bp, bx);
        assert!(r.borrow > 0 && r.borrow < 150_000, "an interior optimum: {}", r.borrow);
        assert!(r.evaluations < 40, "{}", r.evaluations);
    }

    /// Two constant-product hops whose prices are each between 1/2 and 2 and whose cycle is within 2 % below to 8 % above one: an
    /// arbitrage cycle's shape. (A hop paying k units per unit amplifies every rounding step k times, and the noise bound with it:
    /// that is a property of the integer profit, not of the search.)
    fn cpmm_cycle() -> impl Strategy<Value = (Vec<Hop>, u64, u64, u64)> {
        (1_000u64..10_000_000, 1_000u64..10_000_000, 500u64..=2_000, 980u64..=1_080, 0u64..100, 0u64..50, any::<bool>(), 0u64..3_000)
            .prop_map(|(a1, b2, price_milli, edge_milli, f, ff, on_out, hi)| {
                let b1 = a1 * price_milli / 1_000;
                let a2 = b2 * 1_000 / price_milli * edge_milli / 1_000 + 1;
                let mut p2 = cp(b2, a2, f, 10_000);
                p2.fee_on_output = on_out;
                (vec![Hop::Cpmm(cp(a1, b1.max(1), f, 10_000)), Hop::Cpmm(p2)], ff, 10_000, hi)
            })
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(200))]

        // On small ranges the search is held against the brute force: never worse than the best by more than the rounding noise
        // of a few units, and the profit it reports is the exact profit of the borrow it reports.
        #[test]
        fn search_matches_brute_force_on_small_ranges((hops, ffn, ffd, hi) in cpmm_cycle()) {
            let r = optimal_cycle_borrow(&hops, ffn, ffd, 0, 0, hi).unwrap();
            let (_, bp) = brute(&hops, ffn, ffd, 0, hi).unwrap();
            prop_assert!(r.profit <= bp && r.profit >= bp - SEARCH_NOISE, "{} vs {}", r.profit, bp);
            let ready: Vec<_> = hops.iter().map(|h| h.ready().unwrap()).collect();
            let out = ready.iter().try_fold(r.borrow, |a, h| h.out_net(a)).unwrap();
            prop_assert_eq!(r.amount_out, out);
            prop_assert_eq!(r.profit, out as i128 - r.borrow as i128 - r.flash_fee as i128);
        }

        // The prescreen never overstates: a product it passes is above one even computed exactly (two hops, 128-bit exact).
        #[test]
        fn prescreen_never_overstates(p1 in 1u128..1u128 << 66, p2 in 1u128..1u128 << 66, n1 in 0u64..500, n2 in 0u64..500) {
            let (ok, prod) = cycle_fee_prescreen(&[(p1, n1, 10_000), (p2, n2, 10_000)]).unwrap();
            // exact: p1 p2 (1e4 - n1)(1e4 - n2) vs 2^128 * 1e8, compared in 256 bits
            let lhs = U256::mul(p1 * (10_000 - n1 as u128), p2 * (10_000 - n2 as u128));
            let rhs = U256::mul(1u128 << 64, (1u128 << 64) * 100_000_000);
            if ok { prop_assert!(lhs > rhs) }
            prop_assert!(U256::mul(prod, 100_000_000).checked_mul_u128(1u128 << 64).unwrap() <= lhs);
        }
    }

    #[test]
    fn contract_text_carries_every_rule() {
        let text = contract();
        assert!(text.starts_with(&format!("solana_amm/{CONTRACT_VERSION};Q64_SHIFT=64;MIN_SQRT_PRICE_X64=4295048016;")), "{text}");
        for part in ["MAX_SQRT_PRICE_X64=79226673521066979257578248091", "CLMM_FEE_DENOM=1000000", "DLMM_VARIABLE_FEE_SCALE=100000000000",
                     "GOLDEN_NUM=618033988749", "SEARCH_BRUTE_WIDTH=4", "CLOSED_FORM_Q=32"] {
            assert!(text.contains(&format!(";{part}")), "{part} in {text}");
        }
        assert_eq!(text.matches(';').count(), 18);
    }
}
