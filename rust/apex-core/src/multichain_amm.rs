//! Unified Multi-Chain Native u128 AMM Speed-Stack (Wave 28-E): exact integer quotes across HyperEVM / EVM and Sui venues,
//! plus a mixed multi-chain cycle optimal flash-borrow solver.
//!
//!   evm_v3_v4_quote                HyperEVM / EVM Uniswap V3/V4 & Algebra multi-tick Q64.96 (sqrtPriceX96) exact-input swap
//!                                  with dynamic hook fee (fee_ppm + hook_fee_ppm) and zero-liquidity gap crossing
//!   curve_stableswap_quote         Curve StableSwap-NG exact Newton-Raphson invariant D & get_y solver (n_coins 2..=4,
//!                                  explicit a_precise with A_PRECISION=100, original coin order D_P / N^N, <= 255 iterations,
//!                                  fail-closed non-convergence, offpeg_fee_multiplier dynamic fee)
//!   woofi_pmm_quote                WOOFi WooPPV2 sPMM v2 exact 1e18 fixed-point quote (oracle_price_e18, spread_e18,
//!                                  coeff_e18, max_gamma_e18, max_notional_swap, base/quote reserve bounds, quote-leg
//!                                  fee_rate_1e5 rounded up, deterministic fail-closed stale/zero oracle)
//!   sui_deepbook_clob_quote        Sui DeepBook V3 / CLOB level-walking exact-input quote across strictly monotonic
//!                                  (price_q64, qty) book levels with exact lot_size floor & min_size enforcement,
//!                                  taker_fee_ppm rounded up, partial-fill exhausted flag
//!   optimal_multichain_cycle_borrow  2-4 hop mixed multi-chain cycle optimal flash borrow with PR #320's middle-half
//!                                  re-seeded golden-section search and exact flash-loan fee ceil(borrow * num / den)
//!
//! Integers only: u32/u64/u128/i64/i128 plus exact U256 and U512 intermediates. Zero f32, zero f64, zero unsafe, zero wall
//! clock, zero network/disk I/O, zero key/signing access. Outputs round down (mul_div_floor); fees and required inputs round
//! up (mul_div_ceil). Every kernel fails closed on zero, stale, out-of-order, non-convergent or overflowing inputs.
//!
//! apex/core_bridge.py carries a bit-for-bit plain-int Python twin of every kernel and dispatches here only when the build
//! registers the kernel and matches `contract()`.

use std::cmp::Ordering;
use std::fmt;

/// Bumped whenever any rule below changes. apex/core_bridge.py carries the same number and checks `contract()` verbatim.
pub const CONTRACT_VERSION: u32 = 2;

/// Q64.64 fixed point for DeepBook CLOB prices: price * 2^64.
pub const MC_Q64_SHIFT: u32 = 64;
/// Q64.96 fixed point for EVM UniV3/V4 & Algebra sqrt prices: sqrt(price) * 2^96.
pub const MC_Q96_SHIFT: u32 = 96;
/// Uniswap V3 MIN_SQRT_RATIO; MC_MAX_SQRT_PRICE_X96 = 2^127 - 1 (fits u128 & i128 with headroom for bounds validation).
pub const MC_MIN_SQRT_PRICE_X96: u128 = 4_295_128_739;
pub const MC_MAX_SQRT_PRICE_X96: u128 = 170_141_183_460_469_231_731_687_303_715_884_105_727;
/// Parts per million denominator for EVM V3/V4, Curve StableSwap-NG, and DeepBook V3 fees.
pub const MC_FEE_PPM_DENOM: u32 = 1_000_000;
/// Curve StableSwap-NG coin bounds, A_PRECISION=100, MAX_A_PRECISE=10^8, Newton iteration cap, and off-peg cap (100x).
pub const MC_MIN_COINS: usize = 2;
pub const MC_MAX_COINS: usize = 4;
pub const MC_CURVE_A_PRECISION: u128 = 100;
pub const MC_CURVE_MAX_A_PRECISE: u64 = 100_000_000;
pub const MC_CURVE_MAX_ITERATIONS: u32 = 255;
pub const MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM: u32 = 100_000_000;
/// WOOFi WooPPV2 sPMM v2 1e18 fixed-point scale and 1e5 quote-leg fee denominator.
pub const MC_WOOFI_SCALE: u128 = 1_000_000_000_000_000_000;
pub const MC_WOOFI_FEE_RATE_DENOM: u32 = 100_000;
/// O(1) sequence-length caps enforced before iterating or allocating.
pub const MC_MAX_TICKS: usize = 1_024;
pub const MC_MAX_LEVELS: usize = 1_024;
/// A multi-chain cycle has two to four hops.
pub const MC_MIN_HOPS: usize = 2;
pub const MC_MAX_HOPS: usize = 4;
/// 1/phi to twelve digits: the golden-section probe step is max(floor(w * MC_GOLDEN_NUM / MC_GOLDEN_DEN), w / 2 + 1).
pub const MC_GOLDEN_NUM: u128 = 618_033_988_749;
pub const MC_GOLDEN_DEN: u128 = 1_000_000_000_000;
/// At or below this width the search stops narrowing and tries every borrow left.
pub const MC_SEARCH_BRUTE_WIDTH: u64 = 4;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AmmError {
    /// A parameter out of range, out of order, or a fee of 100 % or more.
    Invalid(&'static str),
    /// A value does not fit its integer type.
    Overflow,
    /// Input remains where the pool holds no liquidity or reserves are zero.
    ZeroLiquidity,
    /// Crossing a tick drives liquidity below zero or past u128::MAX.
    LiquidityOutOfRange,
    /// Curve StableSwap-NG Newton-Raphson solver did not converge within max_iterations.
    NonConvergence,
    /// WOOFi oracle timestamp is stale relative to clock_unix_ts and max_oracle_age_secs.
    StaleOracle,
    /// WOOFi sPMM output exceeds the pool's available reserve.
    InsufficientReserve,
    /// WOOFi sPMM quote notional exceeds max_notional_swap.
    NotionalCapExceeded,
    /// WOOFi sPMM gamma exceeds max_gamma_e18.
    MaxGammaExceeded,
    /// WOOFi sPMM spread + gamma drag reaches or exceeds 100 %.
    ExcessiveImpact,
    /// Sui DeepBook V3 order base size is below min_size.
    BelowMinSize,
    /// Every borrow in the range was refused or could not be filled in full.
    NoFeasibleBorrow,
    /// A proved invariant failed; refused defensively.
    Internal,
}

impl fmt::Display for AmmError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AmmError::Invalid(what) => write!(f, "{what}"),
            AmmError::Overflow => write!(f, "overflow: a value does not fit its integer type"),
            AmmError::ZeroLiquidity => write!(f, "zero liquidity where input remains"),
            AmmError::LiquidityOutOfRange => write!(f, "crossing a tick drives liquidity out of range"),
            AmmError::NonConvergence => write!(f, "newton solver failed to converge within max_iterations"),
            AmmError::StaleOracle => write!(f, "stale oracle: elapsed time exceeds max_oracle_age_secs"),
            AmmError::InsufficientReserve => write!(f, "insufficient reserve: quote exceeds pool inventory"),
            AmmError::NotionalCapExceeded => write!(f, "notional cap exceeded: quote notional exceeds max_notional_swap"),
            AmmError::MaxGammaExceeded => write!(f, "max gamma exceeded: sPMM gamma exceeds max_gamma_e18"),
            AmmError::ExcessiveImpact => write!(f, "excessive impact: spread plus gamma reaches or exceeds 100 %"),
            AmmError::BelowMinSize => write!(f, "below min_size: order cannot fill DeepBook V3 minimum base size"),
            AmmError::NoFeasibleBorrow => write!(f, "no borrow in the range can be filled in full"),
            AmmError::Internal => write!(f, "internal: a proved invariant failed"),
        }
    }
}

impl std::error::Error for AmmError {}

// ------------------------------------------------------------------------------------------------ 256-bit & 512-bit arithmetic
const LO64: u128 = u64::MAX as u128;
const LO96: u128 = (1u128 << 96) - 1;

/// Exact unsigned 256-bit integer: hi * 2^128 + lo.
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

    /// v * 2^96, exact for every u128 (at most 224 bits < 256).
    fn shl96(v: u128) -> U256 {
        U256 { hi: v >> 32, lo: v << 96 }
    }

    /// a * b, exact for every pair of u128s.
    fn mul(a: u128, b: u128) -> U256 {
        let (a1, a0, b1, b0) = (a >> 64, a & LO64, b >> 64, b & LO64);
        let (p00, p01, p10, p11) = (a0 * b0, a0 * b1, a1 * b0, a1 * b1);
        let mid = (p00 >> 64) + (p01 & LO64) + (p10 & LO64);
        U256 { hi: p11 + (p01 >> 64) + (p10 >> 64) + (mid >> 64), lo: (p00 & LO64) | (mid << 64) }
    }

    fn to_u128(self) -> Option<u128> {
        (self.hi == 0).then_some(self.lo)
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

    fn abs_diff(self, o: U256) -> U256 {
        if self >= o {
            self.checked_sub(o).unwrap_or(U256::ZERO)
        } else {
            o.checked_sub(self).unwrap_or(U256::ZERO)
        }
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
}

/// (u1 * 2^128 + u0) / v and its remainder for u1 < v (Knuth Algorithm D on 64-bit half words).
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

/// Exact U256 division and remainder; None when d is zero.
fn div_rem_u256(n: U256, d: U256) -> Option<(U256, U256)> {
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
    let k = 128 - d.hi.leading_zeros();
    let d_top = d.shr(k).lo;
    let n_top = n.shr(k);
    let mut q = match d_top.checked_add(1) {
        Some(div) => div_rem_u256(n_top, U256::from_u128(div))?.0.to_u128()?,
        None => n_top.hi,
    };
    let mut r = n.checked_sub(d.checked_mul_u128(q)?)?;
    while r >= d {
        r = r.checked_sub(d)?;
        q += 1;
    }
    Some((U256::from_u128(q), r))
}

/// Exact unsigned 512-bit integer in little-endian 64-bit limbs.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct U512([u64; 8]);

impl Ord for U512 {
    fn cmp(&self, other: &Self) -> Ordering {
        for i in (0..8).rev() {
            match self.0[i].cmp(&other.0[i]) {
                Ordering::Equal => continue,
                ord => return ord,
            }
        }
        Ordering::Equal
    }
}

impl PartialOrd for U512 {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl U512 {
    const ZERO: U512 = U512([0; 8]);

    fn from_u128(v: u128) -> U512 {
        U512([v as u64, (v >> 64) as u64, 0, 0, 0, 0, 0, 0])
    }

    fn from_u256(v: U256) -> U512 {
        U512([v.lo as u64, (v.lo >> 64) as u64, v.hi as u64, (v.hi >> 64) as u64, 0, 0, 0, 0])
    }

    fn to_u128(self) -> Option<u128> {
        if self.0[2..8].iter().all(|&x| x == 0) {
            Some((self.0[0] as u128) | ((self.0[1] as u128) << 64))
        } else {
            None
        }
    }

    fn to_u256(self) -> Option<U256> {
        if self.0[4..8].iter().all(|&x| x == 0) {
            Some(U256 {
                lo: (self.0[0] as u128) | ((self.0[1] as u128) << 64),
                hi: (self.0[2] as u128) | ((self.0[3] as u128) << 64),
            })
        } else {
            None
        }
    }

    fn limbs_len(self) -> usize {
        for i in (0..8).rev() {
            if self.0[i] != 0 {
                return i + 1;
            }
        }
        0
    }

    fn checked_add(self, rhs: U512) -> Option<U512> {
        let mut out = [0u64; 8];
        let mut carry: u128 = 0;
        for i in 0..8 {
            let sum = (self.0[i] as u128) + (rhs.0[i] as u128) + carry;
            out[i] = sum as u64;
            carry = sum >> 64;
        }
        if carry != 0 {
            return None;
        }
        Some(U512(out))
    }

    fn mul_u256(a: U256, b: U256) -> U512 {
        let al = [a.lo as u64, (a.lo >> 64) as u64, a.hi as u64, (a.hi >> 64) as u64];
        let bl = [b.lo as u64, (b.lo >> 64) as u64, b.hi as u64, (b.hi >> 64) as u64];
        let mut out = [0u64; 8];
        for i in 0..4 {
            let mut carry: u128 = 0;
            for j in 0..4 {
                let prod = (al[i] as u128) * (bl[j] as u128) + (out[i + j] as u128) + carry;
                out[i + j] = prod as u64;
                carry = prod >> 64;
            }
            out[i + 4] = carry as u64;
        }
        U512(out)
    }

    fn checked_mul_u128(self, m: u128) -> Option<U512> {
        let ml = [m as u64, (m >> 64) as u64];
        let mut out = [0u64; 8];
        for i in 0..8 {
            if self.0[i] == 0 {
                continue;
            }
            let mut carry: u128 = 0;
            for j in 0..2 {
                let idx = i + j;
                let prod = (self.0[i] as u128) * (ml[j] as u128) + carry;
                if idx >= 8 {
                    if prod != 0 {
                        return None;
                    }
                    carry = 0;
                } else {
                    let sum = prod + (out[idx] as u128);
                    out[idx] = sum as u64;
                    carry = sum >> 64;
                }
            }
            let mut idx = i + 2;
            while carry != 0 {
                if idx >= 8 {
                    return None;
                }
                let sum = (out[idx] as u128) + carry;
                out[idx] = sum as u64;
                carry = sum >> 64;
                idx += 1;
            }
        }
        Some(U512(out))
    }

    /// Exact U512 / U512 via Knuth Algorithm D (base 2^64). Returns None when d == 0.
    fn div_rem(n: U512, d: U512) -> Option<(U512, U512)> {
        let dn = d.limbs_len();
        if dn == 0 {
            return None;
        }
        if n < d {
            return Some((U512::ZERO, n));
        }
        let nn = n.limbs_len();
        if dn == 1 {
            let v = d.0[0] as u128;
            let mut q = [0u64; 8];
            let mut rem: u128 = 0;
            for i in (0..nn).rev() {
                let cur = (rem << 64) | (n.0[i] as u128);
                q[i] = (cur / v) as u64;
                rem = cur % v;
            }
            return Some((U512(q), U512::from_u128(rem)));
        }
        let s = d.0[dn - 1].leading_zeros();
        let mut v = [0u64; 8];
        if s == 0 {
            v[..dn].copy_from_slice(&d.0[..dn]);
        } else {
            for i in (1..dn).rev() {
                v[i] = (d.0[i] << s) | (d.0[i - 1] >> (64 - s));
            }
            v[0] = d.0[0] << s;
        }
        let mut u = [0u64; 9];
        if s == 0 {
            u[..nn].copy_from_slice(&n.0[..nn]);
        } else {
            u[nn] = n.0[nn - 1] >> (64 - s);
            for i in (1..nn).rev() {
                u[i] = (n.0[i] << s) | (n.0[i - 1] >> (64 - s));
            }
            u[0] = n.0[0] << s;
        }
        let m = nn - dn;
        let vn1 = v[dn - 1] as u128;
        let vn0 = v[dn - 2] as u128;
        let mut q = [0u64; 8];
        for j in (0..=m).rev() {
            let u2 = u[j + dn] as u128;
            let u1 = u[j + dn - 1] as u128;
            let u0 = u[j + dn - 2] as u128;
            let (mut qhat, mut rhat) = if u2 >= vn1 {
                (u64::MAX as u128, u1 + vn1)
            } else {
                let num = (u2 << 64) | u1;
                (num / vn1, num % vn1)
            };
            while rhat < (1u128 << 64) && qhat * vn0 > (rhat << 64) | u0 {
                qhat -= 1;
                rhat += vn1;
            }
            let mut mul_carry: u128 = 0;
            let mut borrow: u64 = 0;
            for i in 0..dn {
                let p = qhat * (v[i] as u128) + mul_carry;
                mul_carry = p >> 64;
                let (d1, b1) = u[j + i].overflowing_sub(p as u64);
                let (d2, b2) = d1.overflowing_sub(borrow);
                u[j + i] = d2;
                borrow = (b1 as u64) + (b2 as u64);
            }
            let (d1, b1) = u[j + dn].overflowing_sub(mul_carry as u64);
            let (d2, b2) = d1.overflowing_sub(borrow);
            u[j + dn] = d2;
            if b1 || b2 {
                qhat -= 1;
                let mut carry: u128 = 0;
                for i in 0..dn {
                    let sum = (u[j + i] as u128) + (v[i] as u128) + carry;
                    u[j + i] = sum as u64;
                    carry = sum >> 64;
                }
                u[j + dn] = u[j + dn].wrapping_add(carry as u64);
            }
            q[j] = qhat as u64;
        }
        let mut r = [0u64; 8];
        if s == 0 {
            r[..dn].copy_from_slice(&u[..dn]);
        } else {
            for i in 0..(dn - 1) {
                r[i] = (u[i] >> s) | (u[i + 1] << (64 - s));
            }
            r[dn - 1] = u[dn - 1] >> s;
        }
        Some((U512(q), U512(r)))
    }
}

/// floor(a * b / d), or None when d is zero or the result exceeds u128.
pub(crate) fn mul_div_floor(a: u128, b: u128, d: u128) -> Option<u128> {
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
pub(crate) fn mul_div_ceil(a: u128, b: u128, d: u128) -> Option<u128> {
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

/// ceil(a / d) for d > 0, overflow-free.
fn ceil_div(a: u128, d: u128) -> u128 {
    a / d + (a % d != 0) as u128
}

/// ceil(n / d) as U256, or None on d == 0 or overflow past U256.
fn u512_div_ceil_u256(n: U512, d: U512) -> Option<U256> {
    let (q, r) = U512::div_rem(n, d)?;
    let q256 = q.to_u256()?;
    if r == U512::ZERO {
        Some(q256)
    } else {
        q256.checked_add(U256::ONE)
    }
}

/// ceil(n / d) as u128, or None on d == 0 or overflow past u128.
fn u512_div_ceil_u128(n: U512, d: U512) -> Option<u128> {
    let (q, r) = U512::div_rem(n, d)?;
    let q128 = q.to_u128()?;
    if r == U512::ZERO {
        Some(q128)
    } else {
        q128.checked_add(1)
    }
}

// ------------------------------------------------------------------------------------------------ 1. EVM UniV3/V4 & Algebra (Q96)
/// An initialised EVM V3/V4/Algebra tick: its Q64.96 sqrt price and signed net liquidity delta.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EvmTick {
    pub sqrt_price_x96: u128,
    pub liquidity_net: i128,
}

/// An EVM/HyperEVM Uniswap V3/V4 or Algebra pool in a swap's view.
/// `zero_for_one` sells token0 for token1 (sqrtPriceX96 falls); otherwise sells token1 for token0 (rises).
///
/// CALLER CONTRACT: Callers MUST provide the complete sorted list of ALL initialized ticks between `sqrt_price_x96`
/// and `sqrt_price_limit_x96` in the swap direction (nearest first; one at the current price may lead a `zero_for_one`
/// list). Omitting an intermediate initialized tick causes liquidity over that stretch to be mispriced. Zero-liquidity
/// stretches before a listed tick are crossed for free; an empty tail with input remaining is refused fail-closed.
/// Total effective fee per step is `fee_ppm + hook_fee_ppm` (must be strictly below 1,000,000 ppm).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EvmV3V4Pool {
    pub sqrt_price_x96: u128,
    pub liquidity: u128,
    pub ticks: Vec<EvmTick>,
    pub zero_for_one: bool,
    pub fee_ppm: u32,
    pub hook_fee_ppm: u32,
    pub sqrt_price_limit_x96: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EvmV3V4Quote {
    /// Total input consumed (pool + hook fee included); equals `amount_in` unless `exhausted`.
    pub amount_in_used: u128,
    /// Total fee charged in input token units (LP fee + hook fee, rounded up).
    pub fee: u128,
    /// Dynamic hook fee portion of `fee` (rounded up, `<= fee`).
    pub hook_fee: u128,
    /// Output delivered in output token units (rounded down).
    pub amount_out: u128,
    pub sqrt_price_end_x96: u128,
    pub liquidity_end: u128,
    pub ticks_crossed: u32,
    /// True when the price limit was reached with input left over.
    pub exhausted: bool,
}

fn sqrt_x96_in_range(v: u128) -> bool {
    (MC_MIN_SQRT_PRICE_X96..=MC_MAX_SQRT_PRICE_X96).contains(&v)
}

fn evm_v3_v4_check(p: &EvmV3V4Pool) -> Result<u32, AmmError> {
    let s = p.sqrt_price_x96;
    if !sqrt_x96_in_range(s) {
        return Err(AmmError::Invalid("sqrt_price_x96 out of range"));
    }
    let limit = p.sqrt_price_limit_x96;
    if !sqrt_x96_in_range(limit) || if p.zero_for_one { limit >= s } else { limit <= s } {
        return Err(AmmError::Invalid(
            "sqrt_price_limit_x96 must lie in range, beyond sqrt_price_x96 in the swap's direction",
        ));
    }
    let total_fee_ppm = (p.fee_ppm as u64) + (p.hook_fee_ppm as u64);
    if total_fee_ppm >= MC_FEE_PPM_DENOM as u64 {
        return Err(AmmError::Invalid("total fee (fee_ppm + hook_fee_ppm) must be below 1,000,000"));
    }
    if p.ticks.len() > MC_MAX_TICKS {
        return Err(AmmError::Invalid("too many ticks"));
    }
    let mut prev = s;
    for (i, t) in p.ticks.iter().enumerate() {
        let v = t.sqrt_price_x96;
        if !sqrt_x96_in_range(v) {
            return Err(AmmError::Invalid("tick sqrt_price_x96 out of range"));
        }
        let ordered = if p.zero_for_one { if i == 0 { v <= prev } else { v < prev } } else { v > prev };
        if !ordered {
            return Err(AmmError::Invalid("ticks must run strictly in the swap's direction from sqrt_price_x96"));
        }
        prev = v;
    }
    Ok(total_fee_ppm as u32)
}

/// Token0 delta between Q96 sqrt prices lo <= hi: L * (hi - lo) * 2^96 / (hi * lo), exact nested division.
fn delta_0_x96(lo: u128, hi: u128, liquidity: u128, round_up: bool) -> Option<u128> {
    if lo == hi {
        return Some(0);
    }
    let n = U256::mul(liquidity, hi - lo);
    let (q1, r1) = div_wide(n.hi, n.lo, hi);
    let r1_96 = U256::shl96(r1);
    let (f, fr) = div_wide(r1_96.hi, r1_96.lo, hi);
    let frac = if round_up && fr != 0 { f + 1 } else { f };
    let y = U256::shl96(q1).checked_add(U256::from_u128(frac))?;
    let (q, r) = div_rem_u256(y, U256::from_u128(lo))?;
    let q = q.to_u128()?;
    if round_up && r != U256::ZERO {
        q.checked_add(1)
    } else {
        Some(q)
    }
}

/// Token1 delta between Q96 sqrt prices lo <= hi: L * (hi - lo) / 2^96.
fn delta_1_x96(lo: u128, hi: u128, liquidity: u128, round_up: bool) -> Option<u128> {
    if lo == hi {
        return Some(0);
    }
    let n = U256::mul(liquidity, hi - lo);
    let q = n.shr(MC_Q96_SHIFT).to_u128()?;
    if round_up && (n.lo & LO96) != 0 {
        q.checked_add(1)
    } else {
        Some(q)
    }
}

/// Exact Q96 next sqrt price after `amount` (net of fee) goes into constant liquidity `liquidity`.
///   zero_for_one: ceil(L * s * 2^96 / (L * 2^96 + amount * s)) via exact U512 (never overflows for any u128).
///   !zero_for_one: s + floor(amount * 2^96 / L) via exact U256.
fn next_sqrt_x96_from_input(s: u128, liquidity: u128, amount: u128, zero_for_one: bool) -> Option<u128> {
    if amount == 0 {
        return Some(s);
    }
    if zero_for_one {
        let l96 = U256::shl96(liquidity);
        let num = U512::mul_u256(l96, U256::from_u128(s));
        let den = U512::from_u256(l96).checked_add(U512::from_u256(U256::mul(amount, s)))?;
        u512_div_ceil_u128(num, den)
    } else {
        let dq = div_rem_u256(U256::shl96(amount), U256::from_u128(liquidity))?.0.to_u128()?;
        s.checked_add(dq)
    }
}

struct EvmStep {
    next: u128,
    amount_in: u128,
    amount_out: u128,
    fee: u128,
    hook_fee: u128,
}

fn evm_v3_v4_step(
    s: u128,
    target: u128,
    liquidity: u128,
    remaining: u128,
    total_fee_ppm: u32,
    hook_fee_ppm: u32,
    zero_for_one: bool,
) -> Result<EvmStep, AmmError> {
    let denom = MC_FEE_PPM_DENOM as u128;
    let less_fee = mul_div_floor(remaining, denom - total_fee_ppm as u128, denom).ok_or(AmmError::Internal)?;
    let to_target = if zero_for_one {
        delta_0_x96(target, s, liquidity, true)
    } else {
        delta_1_x96(s, target, liquidity, true)
    };
    let reached = matches!(to_target, Some(v) if v <= less_fee);
    let next = if reached {
        target
    } else {
        next_sqrt_x96_from_input(s, liquidity, less_fee, zero_for_one).ok_or(AmmError::Internal)?
    };
    if next < s.min(target) || next > s.max(target) {
        return Err(AmmError::Internal);
    }
    let amount_in = match (reached, to_target) {
        (true, Some(v)) => v,
        _ => if zero_for_one {
            delta_0_x96(next, s, liquidity, true)
        } else {
            delta_1_x96(s, next, liquidity, true)
        }
        .ok_or(AmmError::Internal)?,
    };
    if amount_in > remaining {
        return Err(AmmError::Internal);
    }
    let amount_out = if zero_for_one {
        delta_1_x96(next, s, liquidity, false)
    } else {
        delta_0_x96(s, next, liquidity, false)
    }
    .ok_or(AmmError::Overflow)?;
    let fee = if next != target {
        remaining - amount_in
    } else {
        mul_div_ceil(amount_in, total_fee_ppm as u128, denom - total_fee_ppm as u128).ok_or(AmmError::Internal)?
    };
    if amount_in.checked_add(fee).map_or(true, |v| v > remaining) {
        return Err(AmmError::Internal);
    }
    let hook_fee = if hook_fee_ppm == 0 || fee == 0 {
        0
    } else {
        mul_div_ceil(fee, hook_fee_ppm as u128, total_fee_ppm as u128).ok_or(AmmError::Internal)?.min(fee)
    };
    Ok(EvmStep { next, amount_in, amount_out, fee, hook_fee })
}

fn cross_liquidity(liquidity: u128, net: i128, zero_for_one: bool) -> Option<u128> {
    if (net >= 0) != zero_for_one {
        liquidity.checked_add(net.unsigned_abs())
    } else {
        liquidity.checked_sub(net.unsigned_abs())
    }
}

fn evm_v3_v4_run(p: &EvmV3V4Pool, total_fee_ppm: u32, amount_in: u128) -> Result<EvmV3V4Quote, AmmError> {
    let limit = p.sqrt_price_limit_x96;
    let (mut s, mut liquidity, mut remaining) = (p.sqrt_price_x96, p.liquidity, amount_in);
    let (mut used, mut fee, mut hook_fee, mut out, mut i) = (0u128, 0u128, 0u128, 0u128, 0usize);
    while remaining > 0 && s != limit {
        let tick = p.ticks.get(i).filter(|t| {
            if p.zero_for_one {
                t.sqrt_price_x96 >= limit
            } else {
                t.sqrt_price_x96 <= limit
            }
        });
        let target = tick.map_or(limit, |t| t.sqrt_price_x96);
        if target != s && liquidity == 0 {
            if tick.is_none() {
                return Err(AmmError::ZeroLiquidity);
            }
            s = target;
        } else if target != s {
            let step = evm_v3_v4_step(s, target, liquidity, remaining, total_fee_ppm, p.hook_fee_ppm, p.zero_for_one)?;
            let spent = step.amount_in + step.fee;
            remaining -= spent;
            used += spent;
            fee += step.fee;
            hook_fee += step.hook_fee;
            out = out.checked_add(step.amount_out).ok_or(AmmError::Overflow)?;
            s = step.next;
        }
        if let Some(t) = tick {
            if s == target {
                liquidity = cross_liquidity(liquidity, t.liquidity_net, p.zero_for_one).ok_or(AmmError::LiquidityOutOfRange)?;
                i += 1;
            }
        }
    }
    Ok(EvmV3V4Quote {
        amount_in_used: used,
        fee,
        hook_fee,
        amount_out: out,
        sqrt_price_end_x96: s,
        liquidity_end: liquidity,
        ticks_crossed: i as u32,
        exhausted: remaining > 0,
    })
}

/// Exact-input Q64.96 multi-tick quote for EVM/HyperEVM Uniswap V3/V4 and Algebra pools.
/// Callers MUST supply the complete sorted initialized tick list up to `sqrt_price_limit_x96`.
pub fn evm_v3_v4_quote(p: &EvmV3V4Pool, amount_in: u128) -> Result<EvmV3V4Quote, AmmError> {
    let total_fee_ppm = evm_v3_v4_check(p)?;
    evm_v3_v4_run(p, total_fee_ppm, amount_in)
}

// ------------------------------------------------------------------------------------------------ 2. Curve StableSwap-NG
/// Curve StableSwap-NG pool configuration (2..=4 coins).
/// `balances` are raw token reserves; `precision_multipliers` scale each coin to a common precision (all 1 for same-decimal pools).
/// `a_precise` is Curve StableSwap-NG's `A_precise()` = `A * A_PRECISION` (`A_PRECISION = 100`), in `[1, MC_CURVE_MAX_A_PRECISE]`
/// with `a_precise * n >= MC_CURVE_A_PRECISION`.
/// `fee_ppm` is the base swap fee in ppm; `offpeg_fee_multiplier_ppm` (> 1,000,000) scales fee upward on depegged pools.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CurveStableSwapPool {
    pub balances: Vec<u128>,
    pub precision_multipliers: Vec<u128>,
    pub coin_in: usize,
    pub coin_out: usize,
    pub a_precise: u64,
    pub fee_ppm: u32,
    pub offpeg_fee_multiplier_ppm: u32,
    pub max_iterations: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CurveQuote {
    pub amount_out: u128,
    pub fee: u128,
    pub effective_fee_ppm: u32,
    pub d_invariant: u128,
    pub iterations_d: u32,
    pub iterations_y: u32,
}

#[derive(Debug, Clone)]
struct CurveReady {
    xp: [u128; MC_MAX_COINS],
    n: usize,
    d_invariant: u128,
    iterations_d: u32,
}

/// Exact Curve StableSwap-NG Vyper `get_D`: iterates coins in original index order (`D_P = D_P * D / x`) and divides
/// once by `N^N`, using `Ann = a_precise * N` and `A_PRECISION = 100`.
fn curve_get_d(xp: &[u128], a_precise: u64, max_iterations: u32) -> Result<(u128, u32), AmmError> {
    let n = xp.len();
    let n_u = n as u128;
    let n_pow_n: u128 = match n {
        2 => 4,
        3 => 27,
        4 => 256,
        _ => return Err(AmmError::Internal),
    };
    let ann = (a_precise as u128) * n_u;
    let mut s = 0u128;
    for &x in xp {
        s = s.checked_add(x).ok_or(AmmError::Overflow)?;
    }
    let mut d = U256::from_u128(s);
    let ann_s_div = div_rem_u256(U256::mul(ann, s), U256::from_u128(MC_CURVE_A_PRECISION))
        .ok_or(AmmError::Internal)?
        .0;
    let ann_minus_ap = ann.checked_sub(MC_CURVE_A_PRECISION).ok_or(AmmError::Internal)?;
    for iter in 1..=max_iterations {
        let mut d_p = d;
        for &x in xp {
            d_p = U512::div_rem(U512::mul_u256(d_p, d), U512::from_u128(x))
                .ok_or(AmmError::Internal)?
                .0
                .to_u256()
                .ok_or(AmmError::Overflow)?;
        }
        d_p = div_rem_u256(d_p, U256::from_u128(n_pow_n)).ok_or(AmmError::Internal)?.0;
        let d_prev = d;
        let n_dp = d_p.checked_mul_u128(n_u).ok_or(AmmError::Overflow)?;
        let num_left = ann_s_div.checked_add(n_dp).ok_or(AmmError::Overflow)?;
        let num = U512::mul_u256(num_left, d);
        let t1 = div_rem_u256(
            d.checked_mul_u128(ann_minus_ap).ok_or(AmmError::Overflow)?,
            U256::from_u128(MC_CURVE_A_PRECISION),
        )
        .ok_or(AmmError::Internal)?
        .0;
        let t2 = d_p.checked_mul_u128(n_u + 1).ok_or(AmmError::Overflow)?;
        let den = t1.checked_add(t2).ok_or(AmmError::Overflow)?;
        d = U512::div_rem(num, U512::from_u256(den))
            .ok_or(AmmError::Internal)?
            .0
            .to_u256()
            .ok_or(AmmError::Overflow)?;
        if d.abs_diff(d_prev) <= U256::ONE {
            return Ok((d.to_u128().ok_or(AmmError::Overflow)?, iter));
        }
    }
    Err(AmmError::NonConvergence)
}

/// Curve StableSwap-NG `get_y` in original coin index order with `A_PRECISION = 100` and ceiling-rounded `c`
/// so `y` is strictly conservative (zero over-quotes vs StableSwap-NG Vyper and zero invariant drops).
fn curve_get_y(i: usize, j: usize, x_new: u128, xp: &[u128], a_precise: u64, d: u128, max_iterations: u32) -> Result<(u128, u32), AmmError> {
    let n = xp.len();
    let n_u = n as u128;
    let ann = (a_precise as u128) * n_u;
    let d_u = U256::from_u128(d);
    let mut s_prime = U256::ZERO;
    let mut c = d_u;
    for (k, &x) in xp.iter().enumerate() {
        if k == j {
            continue;
        }
        let xk = if k == i { x_new } else { x };
        s_prime = s_prime.checked_add(U256::from_u128(xk)).ok_or(AmmError::Overflow)?;
        let denom = U256::from_u128(xk).checked_mul_u128(n_u).ok_or(AmmError::Overflow)?;
        c = u512_div_ceil_u256(U512::mul_u256(c, d_u), U512::from_u256(denom)).ok_or(AmmError::Overflow)?;
    }
    let d_ap = U256::mul(d, MC_CURVE_A_PRECISION);
    c = u512_div_ceil_u256(U512::mul_u256(c, d_ap), U512::from_u128(ann * n_u)).ok_or(AmmError::Overflow)?;
    let b_add = div_rem_u256(d_ap, U256::from_u128(ann)).ok_or(AmmError::Internal)?.0;
    let b = s_prime.checked_add(b_add).ok_or(AmmError::Overflow)?;
    let mut y = d_u;
    for iter in 1..=max_iterations {
        let y_prev = y;
        let num = U512::mul_u256(y, y).checked_add(U512::from_u256(c)).ok_or(AmmError::Overflow)?;
        let two_y_b = y
            .checked_add(y)
            .and_then(|v| v.checked_add(b))
            .ok_or(AmmError::Overflow)?;
        let den = two_y_b.checked_sub(d_u).filter(|v| *v > U256::ZERO).ok_or(AmmError::NonConvergence)?;
        y = U512::div_rem(num, U512::from_u256(den))
            .ok_or(AmmError::Internal)?
            .0
            .to_u256()
            .ok_or(AmmError::Overflow)?;
        if y.abs_diff(y_prev) <= U256::ONE {
            return Ok((y.to_u128().ok_or(AmmError::Overflow)?, iter));
        }
    }
    Err(AmmError::NonConvergence)
}

fn curve_dynamic_fee_ppm(xpi: u128, xpj: u128, base_fee_ppm: u32, offpeg_multiplier_ppm: u32) -> Result<u32, AmmError> {
    if offpeg_multiplier_ppm <= MC_FEE_PPM_DENOM || base_fee_ppm == 0 {
        return Ok(base_fee_ppm);
    }
    let scale = MC_FEE_PPM_DENOM as u128;
    let m = offpeg_multiplier_ppm as u128;
    let sum = U256::from_u128(xpi).checked_add(U256::from_u128(xpj)).ok_or(AmmError::Overflow)?;
    if sum == U256::ZERO {
        return Ok(base_fee_ppm);
    }
    let xps2 = U512::mul_u256(sum, sum);
    let prod = U256::mul(xpi, xpj);
    let four_prod_diff = U512::from_u256(prod)
        .checked_mul_u128(4 * (m - scale))
        .ok_or(AmmError::Overflow)?;
    let (term_q, _) = U512::div_rem(four_prod_diff, xps2).ok_or(AmmError::Internal)?;
    let term = term_q.to_u128().ok_or(AmmError::Overflow)?;
    let denom = term.checked_add(scale).ok_or(AmmError::Overflow)?;
    let dyn_fee = mul_div_ceil(m, base_fee_ppm as u128, denom).ok_or(AmmError::Overflow)?;
    if dyn_fee >= scale {
        return Err(AmmError::Invalid("effective dynamic fee reaches or exceeds 100 %"));
    }
    Ok(dyn_fee as u32)
}

fn curve_ready(p: &CurveStableSwapPool) -> Result<CurveReady, AmmError> {
    let n = p.balances.len();
    if !(MC_MIN_COINS..=MC_MAX_COINS).contains(&n) {
        return Err(AmmError::Invalid("Curve StableSwap-NG requires 2 to 4 coins"));
    }
    if p.precision_multipliers.len() != n {
        return Err(AmmError::Invalid("precision_multipliers length must match balances length"));
    }
    if p.coin_in >= n || p.coin_out >= n || p.coin_in == p.coin_out {
        return Err(AmmError::Invalid("coin_in and coin_out must be distinct valid coin indices"));
    }
    if p.a_precise == 0 || p.a_precise > MC_CURVE_MAX_A_PRECISE || (p.a_precise as u128) * (n as u128) < MC_CURVE_A_PRECISION {
        return Err(AmmError::Invalid(
            "a_precise must be in 1..=MC_CURVE_MAX_A_PRECISE with a_precise * n >= MC_CURVE_A_PRECISION",
        ));
    }
    if p.fee_ppm >= MC_FEE_PPM_DENOM {
        return Err(AmmError::Invalid("fee_ppm must be below 1,000,000"));
    }
    if p.offpeg_fee_multiplier_ppm > MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM {
        return Err(AmmError::Invalid("offpeg_fee_multiplier_ppm exceeds maximum"));
    }
    if p.max_iterations == 0 || p.max_iterations > MC_CURVE_MAX_ITERATIONS {
        return Err(AmmError::Invalid("max_iterations must be between 1 and 255"));
    }
    let mut xp = [0u128; MC_MAX_COINS];
    for k in 0..n {
        if p.precision_multipliers[k] == 0 {
            return Err(AmmError::Invalid("precision_multipliers must be positive"));
        }
        if p.balances[k] == 0 {
            return Err(AmmError::ZeroLiquidity);
        }
        xp[k] = p.balances[k].checked_mul(p.precision_multipliers[k]).ok_or(AmmError::Overflow)?;
    }
    let (d_invariant, iterations_d) = curve_get_d(&xp[..n], p.a_precise, p.max_iterations)?;
    Ok(CurveReady { xp, n, d_invariant, iterations_d })
}

fn curve_run(p: &CurveStableSwapPool, r: &CurveReady, amount_in: u128) -> Result<CurveQuote, AmmError> {
    if amount_in == 0 {
        let eff_fee = curve_dynamic_fee_ppm(
            r.xp[p.coin_in],
            r.xp[p.coin_out],
            p.fee_ppm,
            p.offpeg_fee_multiplier_ppm,
        )?;
        return Ok(CurveQuote {
            amount_out: 0,
            fee: 0,
            effective_fee_ppm: eff_fee,
            d_invariant: r.d_invariant,
            iterations_d: r.iterations_d,
            iterations_y: 0,
        });
    }
    let dx_scaled = amount_in
        .checked_mul(p.precision_multipliers[p.coin_in])
        .ok_or(AmmError::Overflow)?;
    let x_new = r.xp[p.coin_in].checked_add(dx_scaled).ok_or(AmmError::Overflow)?;
    let (y, iterations_y) = curve_get_y(
        p.coin_in,
        p.coin_out,
        x_new,
        &r.xp[..r.n],
        p.a_precise,
        r.d_invariant,
        p.max_iterations,
    )?;
    let dy_scaled = if r.xp[p.coin_out] > y.saturating_add(1) {
        r.xp[p.coin_out] - y - 1
    } else {
        0
    };
    let xpi = r.xp[p.coin_in] + (dx_scaled / 2);
    let xpj = r.xp[p.coin_out].min(y) + (r.xp[p.coin_out].abs_diff(y) / 2);
    let eff_fee = curve_dynamic_fee_ppm(xpi, xpj, p.fee_ppm, p.offpeg_fee_multiplier_ppm)?;
    let dy_gross_native = dy_scaled / p.precision_multipliers[p.coin_out];
    let fee = mul_div_ceil(dy_gross_native, eff_fee as u128, MC_FEE_PPM_DENOM as u128).ok_or(AmmError::Overflow)?;
    let amount_out = dy_gross_native.saturating_sub(fee);
    Ok(CurveQuote {
        amount_out,
        fee,
        effective_fee_ppm: eff_fee,
        d_invariant: r.d_invariant,
        iterations_d: r.iterations_d,
        iterations_y,
    })
}

/// Exact-input Curve StableSwap-NG quote for 2..=4 coin pools using explicit `a_precise` (`A * 100`).
pub fn curve_stableswap_quote(p: &CurveStableSwapPool, amount_in: u128) -> Result<CurveQuote, AmmError> {
    let r = curve_ready(p)?;
    curve_run(p, &r, amount_in)
}

// ------------------------------------------------------------------------------------------------ 3. WOOFi WooPPV2 sPMM v2
/// WOOFi WooPPV2 sPMM v2 pool snapshot in exact fixed point (1e18 scale, 1e5 quote-leg fee, explicit clock).
///
/// PARAMETER UNITS & BOUNDS (matching on-chain `WooPPV2.sol`):
/// - `oracle_price_e18`: quote per base scaled by `1e18` (must be `> 0`).
/// - `spread_e18`: half-spread `s` scaled by `1e18` (`0 <= spread_e18 < 1e18`; e.g., 10 bps = `1_000_000_000_000_000`).
/// - `coeff_e18`: slippage coefficient `k` scaled by `1e18` (`0 <= coeff_e18 <= 1e18`); slippage is
///   `gamma_e18 = ceil(coeff_e18 * quote_notional / 1e18)` (NO division by `quote_reserve`). Caller scales
///   `coeff_e18` to match the quote token unit convention (1e18-normalized quote notional in WooPPV2).
/// - `max_gamma_e18`: fail-closed ceiling on `gamma_e18` (`1 <= max_gamma_e18 < 1e18`); rejects `gamma_e18 > max_gamma_e18`.
/// - `max_notional_swap`: fail-closed ceiling on quote-side swap notional in raw quote units (`> 0`).
/// - `base_reserve`, `quote_reserve`: pool inventory in raw base/quote token units (`> 0`).
/// - `fee_rate_1e5`: quote-leg swap fee in parts per `100_000` (`0 <= fee_rate_1e5 < 100_000`), rounded UP as
///   `ceil(quote * fee_rate_1e5 / 100_000)` on gross quote output (`sell_base=true`) or quote input (`sell_base=false`).
/// - `clock_unix_ts`, `oracle_timestamp`, `max_oracle_age_secs`: deterministic freshness guard (fails closed on skew/stale).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WoofiPmmPool {
    pub oracle_price_e18: u128,
    pub spread_e18: u128,
    pub coeff_e18: u128,
    pub max_gamma_e18: u128,
    pub max_notional_swap: u128,
    pub base_reserve: u128,
    pub quote_reserve: u128,
    pub fee_rate_1e5: u32,
    pub sell_base: bool,
    pub clock_unix_ts: i64,
    pub oracle_timestamp: i64,
    pub max_oracle_age_secs: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WoofiQuote {
    /// Quote-side notional evaluated on the sPMM curve (gross spot quote if `sell_base`, net quote input if `!sell_base`).
    pub quote_notional: u128,
    /// Quote-leg fee in raw quote units, rounded UP (`ceil(quote * fee_rate_1e5 / 100_000)`).
    pub fee: u128,
    /// Net delivered output (quote units if `sell_base`, base units if `!sell_base`), rounded DOWN.
    pub amount_out: u128,
    /// sPMM slippage `gamma_e18 = ceil(coeff_e18 * quote_notional / 1e18)`.
    pub gamma_e18: u128,
    /// Effective sPMM price factor `1e18 - spread_e18 - gamma_e18`.
    pub effective_factor_e18: u128,
}

fn woofi_check(p: &WoofiPmmPool) -> Result<(), AmmError> {
    if p.oracle_price_e18 == 0 {
        return Err(AmmError::Invalid("oracle_price_e18 must be positive"));
    }
    if p.spread_e18 >= MC_WOOFI_SCALE {
        return Err(AmmError::Invalid("spread_e18 must be below 1e18"));
    }
    if p.coeff_e18 > MC_WOOFI_SCALE {
        return Err(AmmError::Invalid("coeff_e18 must be at most 1e18"));
    }
    if p.max_gamma_e18 == 0 || p.max_gamma_e18 >= MC_WOOFI_SCALE {
        return Err(AmmError::Invalid("max_gamma_e18 must be between 1 and 1e18 - 1"));
    }
    if p.max_notional_swap == 0 {
        return Err(AmmError::Invalid("max_notional_swap must be positive"));
    }
    if p.fee_rate_1e5 >= MC_WOOFI_FEE_RATE_DENOM {
        return Err(AmmError::Invalid("fee_rate_1e5 must be below 100,000"));
    }
    if p.base_reserve == 0 || p.quote_reserve == 0 {
        return Err(AmmError::ZeroLiquidity);
    }
    let elapsed = p
        .clock_unix_ts
        .checked_sub(p.oracle_timestamp)
        .filter(|e| *e >= 0)
        .ok_or(AmmError::Invalid("clock_unix_ts is before oracle_timestamp"))?;
    if (elapsed as u64) > p.max_oracle_age_secs {
        return Err(AmmError::StaleOracle);
    }
    Ok(())
}

fn woofi_run(p: &WoofiPmmPool, amount_in: u128) -> Result<WoofiQuote, AmmError> {
    if amount_in == 0 {
        return Ok(WoofiQuote {
            quote_notional: 0,
            fee: 0,
            amount_out: 0,
            gamma_e18: 0,
            effective_factor_e18: MC_WOOFI_SCALE - p.spread_e18,
        });
    }
    if p.sell_base {
        let quote_notional = mul_div_floor(amount_in, p.oracle_price_e18, MC_WOOFI_SCALE).ok_or(AmmError::Overflow)?;
        if quote_notional > p.max_notional_swap {
            return Err(AmmError::NotionalCapExceeded);
        }
        let gamma_e18 = mul_div_ceil(p.coeff_e18, quote_notional, MC_WOOFI_SCALE).ok_or(AmmError::Overflow)?;
        if gamma_e18 > p.max_gamma_e18 {
            return Err(AmmError::MaxGammaExceeded);
        }
        let total_drag_e18 = p.spread_e18.checked_add(gamma_e18).ok_or(AmmError::ExcessiveImpact)?;
        if total_drag_e18 >= MC_WOOFI_SCALE {
            return Err(AmmError::ExcessiveImpact);
        }
        let factor_e18 = MC_WOOFI_SCALE - total_drag_e18;
        let quote_gross = mul_div_floor(quote_notional, factor_e18, MC_WOOFI_SCALE).ok_or(AmmError::Overflow)?;
        if quote_gross > p.quote_reserve {
            return Err(AmmError::InsufficientReserve);
        }
        let fee = mul_div_ceil(quote_gross, p.fee_rate_1e5 as u128, MC_WOOFI_FEE_RATE_DENOM as u128)
            .ok_or(AmmError::Overflow)?;
        let amount_out = quote_gross - fee;
        Ok(WoofiQuote {
            quote_notional,
            fee,
            amount_out,
            gamma_e18,
            effective_factor_e18: factor_e18,
        })
    } else {
        let fee = mul_div_ceil(amount_in, p.fee_rate_1e5 as u128, MC_WOOFI_FEE_RATE_DENOM as u128)
            .ok_or(AmmError::Overflow)?;
        let quote_notional = amount_in - fee;
        if quote_notional == 0 {
            return Ok(WoofiQuote {
                quote_notional: 0,
                fee,
                amount_out: 0,
                gamma_e18: 0,
                effective_factor_e18: MC_WOOFI_SCALE - p.spread_e18,
            });
        }
        if quote_notional > p.max_notional_swap {
            return Err(AmmError::NotionalCapExceeded);
        }
        let gamma_e18 = mul_div_ceil(p.coeff_e18, quote_notional, MC_WOOFI_SCALE).ok_or(AmmError::Overflow)?;
        if gamma_e18 > p.max_gamma_e18 {
            return Err(AmmError::MaxGammaExceeded);
        }
        let total_drag_e18 = p.spread_e18.checked_add(gamma_e18).ok_or(AmmError::ExcessiveImpact)?;
        if total_drag_e18 >= MC_WOOFI_SCALE {
            return Err(AmmError::ExcessiveImpact);
        }
        let factor_e18 = MC_WOOFI_SCALE - total_drag_e18;
        let base_gross = mul_div_floor(quote_notional, MC_WOOFI_SCALE, p.oracle_price_e18).ok_or(AmmError::Overflow)?;
        let amount_out = mul_div_floor(base_gross, factor_e18, MC_WOOFI_SCALE).ok_or(AmmError::Overflow)?;
        if amount_out > p.base_reserve {
            return Err(AmmError::InsufficientReserve);
        }
        Ok(WoofiQuote {
            quote_notional,
            fee,
            amount_out,
            gamma_e18,
            effective_factor_e18: factor_e18,
        })
    }
}

/// Exact-input WOOFi WooPPV2 sPMM v2 quote with fail-closed oracle freshness, max_gamma, max_notional_swap and reserve bounds.
pub fn woofi_pmm_quote(p: &WoofiPmmPool, amount_in: u128) -> Result<WoofiQuote, AmmError> {
    woofi_check(p)?;
    woofi_run(p, amount_in)
}

// ------------------------------------------------------------------------------------------------ 4. Sui DeepBook V3 CLOB
/// One aggregated order-book level: quote-per-base price in Q64.64 and available base quantity (a multiple of `lot_size`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClobLevel {
    pub price_q64: u128,
    pub qty: u128,
}

/// Sui DeepBook V3 / CLOB book side in a swap's direction with exact `lot_size` floor & `min_size` enforcement.
/// `sell_base = true`: selling base into bids (prices strictly descending);
/// `sell_base = false`: selling quote into asks (prices strictly ascending).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeepBookClobPool {
    pub levels: Vec<ClobLevel>,
    pub sell_base: bool,
    pub taker_fee_ppm: u32,
    pub lot_size: u128,
    pub min_size: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DeepBookQuote {
    /// Total input consumed across filled full lots (taker fee included); excludes unfillable sub-lot dust.
    pub amount_in_used: u128,
    pub fee: u128,
    pub amount_out: u128,
    pub levels_used: u32,
    pub last_price_q64: u128,
    /// True when every book level was consumed with input remaining.
    pub exhausted: bool,
}

fn deepbook_check(p: &DeepBookClobPool) -> Result<(), AmmError> {
    if p.taker_fee_ppm >= MC_FEE_PPM_DENOM {
        return Err(AmmError::Invalid("taker_fee_ppm must be below 1,000,000"));
    }
    if p.lot_size == 0 {
        return Err(AmmError::Invalid("lot_size must be positive"));
    }
    if p.min_size == 0 || p.min_size < p.lot_size || p.min_size % p.lot_size != 0 {
        return Err(AmmError::Invalid("min_size must be a positive multiple of lot_size"));
    }
    if p.levels.len() > MC_MAX_LEVELS {
        return Err(AmmError::Invalid("too many book levels"));
    }
    let mut prev_price: Option<u128> = None;
    for lvl in &p.levels {
        if lvl.price_q64 == 0 {
            return Err(AmmError::Invalid("level price_q64 must be positive"));
        }
        if lvl.qty == 0 || lvl.qty % p.lot_size != 0 {
            return Err(AmmError::Invalid("level qty must be a positive multiple of lot_size"));
        }
        if let Some(prev) = prev_price {
            let ordered = if p.sell_base { lvl.price_q64 < prev } else { lvl.price_q64 > prev };
            if !ordered {
                return Err(AmmError::Invalid("levels must be strictly monotonic in price for the swap direction"));
            }
        }
        prev_price = Some(lvl.price_q64);
    }
    Ok(())
}

fn deepbook_run(p: &DeepBookClobPool, amount_in: u128) -> Result<DeepBookQuote, AmmError> {
    let denom = MC_FEE_PPM_DENOM as u128;
    let fee_rate = p.taker_fee_ppm as u128;
    let one = 1u128 << MC_Q64_SHIFT;
    if amount_in == 0 {
        return Ok(DeepBookQuote {
            amount_in_used: 0,
            fee: 0,
            amount_out: 0,
            levels_used: 0,
            last_price_q64: 0,
            exhausted: false,
        });
    }
    if p.sell_base {
        // Order base quantity after fee must reach min_size even before touching the book.
        let total_raw_fee = mul_div_ceil(amount_in, fee_rate, denom).ok_or(AmmError::Overflow)?;
        let total_raw_base = amount_in - total_raw_fee;
        let max_lots_base = (total_raw_base / p.lot_size) * p.lot_size;
        if max_lots_base < p.min_size {
            return Err(AmmError::BelowMinSize);
        }
    }
    let mut remaining = amount_in;
    let (mut used, mut fee, mut out, mut levels_used, mut last_price, mut base_filled_total) =
        (0u128, 0u128, 0u128, 0u32, 0u128, 0u128);
    let mut stopped_on_partial = false;
    for lvl in &p.levels {
        let max_in_net = if p.sell_base {
            lvl.qty
        } else {
            mul_div_ceil(lvl.qty, lvl.price_q64, one).ok_or(AmmError::Overflow)?
        };
        let max_fee = mul_div_ceil(max_in_net, fee_rate, denom - fee_rate).ok_or(AmmError::Overflow)?;
        let with_fee = max_in_net.checked_add(max_fee).ok_or(AmmError::Overflow)?;
        if remaining >= with_fee {
            let step_out = if p.sell_base {
                mul_div_floor(lvl.qty, lvl.price_q64, one).ok_or(AmmError::Overflow)?
            } else {
                lvl.qty
            };
            remaining -= with_fee;
            used += with_fee;
            fee += max_fee;
            out = out.checked_add(step_out).ok_or(AmmError::Overflow)?;
            base_filled_total = base_filled_total.checked_add(lvl.qty).ok_or(AmmError::Overflow)?;
            levels_used += 1;
            last_price = lvl.price_q64;
            if remaining == 0 {
                break;
            }
        } else {
            // Partial level fill: strictly floor base quantity to an integer multiple of lot_size.
            let raw_fee = mul_div_ceil(remaining, fee_rate, denom).ok_or(AmmError::Overflow)?;
            let net_in = remaining - raw_fee;
            let raw_base = if p.sell_base {
                net_in.min(lvl.qty)
            } else {
                mul_div_floor(net_in, one, lvl.price_q64).ok_or(AmmError::Overflow)?.min(lvl.qty)
            };
            let base_filled = (raw_base / p.lot_size) * p.lot_size;
            stopped_on_partial = true;
            if base_filled == 0 {
                break;
            }
            let req_net = if p.sell_base {
                base_filled
            } else {
                mul_div_ceil(base_filled, lvl.price_q64, one).ok_or(AmmError::Overflow)?
            };
            let step_fee = mul_div_ceil(req_net, fee_rate, denom - fee_rate).ok_or(AmmError::Overflow)?;
            let step_used = req_net.checked_add(step_fee).ok_or(AmmError::Overflow)?;
            if step_used > remaining {
                return Err(AmmError::Internal);
            }
            let step_out = if p.sell_base {
                mul_div_floor(base_filled, lvl.price_q64, one).ok_or(AmmError::Overflow)?
            } else {
                base_filled
            };
            remaining -= step_used;
            used += step_used;
            fee += step_fee;
            out = out.checked_add(step_out).ok_or(AmmError::Overflow)?;
            base_filled_total = base_filled_total.checked_add(base_filled).ok_or(AmmError::Overflow)?;
            levels_used += 1;
            last_price = lvl.price_q64;
            break;
        }
    }
    let book_exhausted = !stopped_on_partial && remaining > 0;
    if base_filled_total < p.min_size && (!book_exhausted || !p.sell_base) {
        return Err(AmmError::BelowMinSize);
    }
    Ok(DeepBookQuote {
        amount_in_used: used,
        fee,
        amount_out: out,
        levels_used,
        last_price_q64: last_price,
        exhausted: book_exhausted,
    })
}

/// Exact-input level-walking quote across a Sui DeepBook V3 / CLOB book side with exact `lot_size` & `min_size`.
pub fn sui_deepbook_clob_quote(p: &DeepBookClobPool, amount_in: u128) -> Result<DeepBookQuote, AmmError> {
    deepbook_check(p)?;
    deepbook_run(p, amount_in)
}

// ------------------------------------------------------------------------------------------------ 5. Multi-Chain Cycle Optimal Borrow
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MultiChainHop {
    EvmV3V4(EvmV3V4Pool),
    CurveStableswap(CurveStableSwapPool),
    WoofiPmm(WoofiPmmPool),
    SuiDeepbookClob(DeepBookClobPool),
}

enum ReadyHop<'a> {
    EvmV3V4(&'a EvmV3V4Pool, u32),
    CurveStableswap(&'a CurveStableSwapPool, CurveReady),
    WoofiPmm(&'a WoofiPmmPool),
    SuiDeepbookClob(&'a DeepBookClobPool),
}

impl MultiChainHop {
    fn ready(&self) -> Result<ReadyHop<'_>, AmmError> {
        Ok(match self {
            MultiChainHop::EvmV3V4(p) => ReadyHop::EvmV3V4(p, evm_v3_v4_check(p)?),
            MultiChainHop::CurveStableswap(p) => ReadyHop::CurveStableswap(p, curve_ready(p)?),
            MultiChainHop::WoofiPmm(p) => {
                woofi_check(p)?;
                ReadyHop::WoofiPmm(p)
            }
            MultiChainHop::SuiDeepbookClob(p) => {
                deepbook_check(p)?;
                ReadyHop::SuiDeepbookClob(p)
            }
        })
    }
}

impl ReadyHop<'_> {
    fn out_net(&self, amount: u128) -> Option<u128> {
        match self {
            ReadyHop::EvmV3V4(p, total_fee) => evm_v3_v4_run(p, *total_fee, amount).ok().filter(|q| !q.exhausted).map(|q| q.amount_out),
            ReadyHop::CurveStableswap(p, ready) => curve_run(p, ready, amount).ok().map(|q| q.amount_out),
            ReadyHop::WoofiPmm(p) => woofi_run(p, amount).ok().map(|q| q.amount_out),
            ReadyHop::SuiDeepbookClob(p) => deepbook_run(p, amount).ok().filter(|q| !q.exhausted).map(|q| q.amount_out),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MultiChainCycleBorrow {
    pub borrow: u64,
    pub amount_out: u128,
    pub flash_fee: u128,
    pub profit: i128,
    pub evaluations: u32,
}

/// Exact flash-loan fee: ceil(borrow * num / den).
pub fn multichain_flash_fee(borrow: u64, num: u64, den: u64) -> u128 {
    ceil_div(borrow as u128 * num as u128, den as u128)
}

type Priced = Option<(i128, u128, u128)>;

fn better(p: &Priced, q: &Priced) -> bool {
    match (p, q) {
        (Some(a), Some(b)) => a.0 > b.0,
        (Some(_), None) => true,
        _ => false,
    }
}

fn net_profit(amount_out: u128, borrow: u64, flash_fee: u128) -> Option<i128> {
    let cost = (borrow as u128).checked_add(flash_fee)?;
    if amount_out >= cost {
        let diff = amount_out - cost;
        (diff <= i128::MAX as u128).then_some(diff as i128)
    } else {
        let diff = cost - amount_out;
        (diff <= i128::MAX as u128).then_some(-(diff as i128))
    }
}

/// Optimal flash borrow in [borrow_min, borrow_max] across a 2-4 hop mixed multi-chain cycle.
/// Uses PR #320's middle-half re-seeded golden-section search with step(w) = max(floor(w * MC_GOLDEN_NUM / MC_GOLDEN_DEN), w / 2 + 1).
pub fn optimal_multichain_cycle_borrow(
    hops: &[MultiChainHop],
    flash_fee_num: u64,
    flash_fee_den: u64,
    borrow_min: u64,
    borrow_max: u64,
) -> Result<MultiChainCycleBorrow, AmmError> {
    if !(MC_MIN_HOPS..=MC_MAX_HOPS).contains(&hops.len()) {
        return Err(AmmError::Invalid("a cycle has 2 to 4 hops"));
    }
    if flash_fee_den == 0 || flash_fee_num > flash_fee_den {
        return Err(AmmError::Invalid("the flash fee must be at most 100 % (flash_fee_num <= flash_fee_den)"));
    }
    if borrow_min > borrow_max {
        return Err(AmmError::Invalid("borrow_min above borrow_max"));
    }
    let ready = hops.iter().map(MultiChainHop::ready).collect::<Result<Vec<_>, _>>()?;
    let mut evaluations = 0u32;
    let mut price = |x: u64| -> Priced {
        evaluations += 1;
        let mut amount = x as u128;
        for hop in &ready {
            amount = hop.out_net(amount)?;
        }
        let fee = multichain_flash_fee(x, flash_fee_num, flash_fee_den);
        let profit = net_profit(amount, x, fee)?;
        Some((profit, amount, fee))
    };
    let step = |w: u64| ((w as u128 * MC_GOLDEN_NUM / MC_GOLDEN_DEN) as u64).max(w / 2 + 1);
    let central = |r: u64, a: u64, b: u64| {
        let (off, w) = ((r - a) as u128, (b - a) as u128);
        4 * off >= w && 4 * off <= 3 * w
    };
    let (mut a, mut b) = (borrow_min, borrow_max);
    if b - a > MC_SEARCH_BRUTE_WIDTH {
        let (mut x1, mut x2) = (b - step(b - a), a + step(b - a));
        let (mut f1, mut f2) = (price(x1), price(x2));
        while b - a > MC_SEARCH_BRUTE_WIDTH {
            if better(&f2, &f1) {
                (a, x1, f1) = (x1, x2, f2);
                if b - a <= MC_SEARCH_BRUTE_WIDTH {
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
                if b - a <= MC_SEARCH_BRUTE_WIDTH {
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
    let mut best: Option<(u64, (i128, u128, u128))> = None;
    for x in a..=b {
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
    Ok(MultiChainCycleBorrow { borrow, amount_out, flash_fee, profit, evaluations })
}

/// Every rule and constant the Python twin must share before dispatching to this build (100% isolated MC_* namespace).
pub fn contract() -> String {
    let fields: [(&str, i128); 20] = [
        ("MC_Q64_SHIFT", MC_Q64_SHIFT as i128),
        ("MC_Q96_SHIFT", MC_Q96_SHIFT as i128),
        ("MC_MIN_SQRT_PRICE_X96", MC_MIN_SQRT_PRICE_X96 as i128),
        ("MC_MAX_SQRT_PRICE_X96", MC_MAX_SQRT_PRICE_X96 as i128),
        ("MC_FEE_PPM_DENOM", MC_FEE_PPM_DENOM as i128),
        ("MC_MIN_COINS", MC_MIN_COINS as i128),
        ("MC_MAX_COINS", MC_MAX_COINS as i128),
        ("MC_CURVE_A_PRECISION", MC_CURVE_A_PRECISION as i128),
        ("MC_CURVE_MAX_A_PRECISE", MC_CURVE_MAX_A_PRECISE as i128),
        ("MC_CURVE_MAX_ITERATIONS", MC_CURVE_MAX_ITERATIONS as i128),
        ("MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM", MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM as i128),
        ("MC_WOOFI_SCALE", MC_WOOFI_SCALE as i128),
        ("MC_WOOFI_FEE_RATE_DENOM", MC_WOOFI_FEE_RATE_DENOM as i128),
        ("MC_MAX_TICKS", MC_MAX_TICKS as i128),
        ("MC_MAX_LEVELS", MC_MAX_LEVELS as i128),
        ("MC_MIN_HOPS", MC_MIN_HOPS as i128),
        ("MC_MAX_HOPS", MC_MAX_HOPS as i128),
        ("MC_GOLDEN_NUM", MC_GOLDEN_NUM as i128),
        ("MC_GOLDEN_DEN", MC_GOLDEN_DEN as i128),
        ("MC_SEARCH_BRUTE_WIDTH", MC_SEARCH_BRUTE_WIDTH as i128),
    ];
    let mut text = format!("multichain_amm/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

/// Strict PyO3 boundary wrappers registered into `apex_core` by `register` (feature "python").
/// Every integer arrives as `&Bound<PyAny>` and refuses Python `bool` and `numpy.bool_` with `TypeError`.
/// Only exact `PyTuple` and `PyList` (never subclasses like LiarList) are accepted for sequences, with O(1) `max_len`
/// checks before iterating/allocating.
#[cfg(feature = "python")]
pub mod pybind {
    use pyo3::exceptions::{PyTypeError, PyValueError};
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyList, PyTuple};

    use super::{
        AmmError, ClobLevel, CurveStableSwapPool, DeepBookClobPool, EvmTick, EvmV3V4Pool, MultiChainHop, WoofiPmmPool,
        MC_MAX_COINS, MC_MAX_HOPS, MC_MAX_LEVELS, MC_MAX_TICKS,
    };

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

    fn int_i128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i128> {
        no_bool(value, what)?;
        value.extract::<i128>()
    }

    /// Strict exact tuple/list extractor (rejects subclasses such as LiarList) with O(1) length bound checked BEFORE iterating.
    fn items<'py>(value: &Bound<'py, PyAny>, what: &str, max: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let too_many = |n: usize| PyValueError::new_err(format!("{what}: {n} items, at most {max}"));
        if value.is_exact_instance_of::<PyTuple>() {
            let t = value.cast::<PyTuple>()?;
            if t.len() > max {
                return Err(too_many(t.len()));
            }
            return Ok(t.iter().collect());
        }
        if value.is_exact_instance_of::<PyList>() {
            let l = value.cast::<PyList>()?;
            if l.len() > max {
                return Err(too_many(l.len()));
            }
            return Ok(l.iter().collect());
        }
        Err(PyTypeError::new_err(format!("{what} must be an exact tuple or list")))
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

    fn evm_v3_v4_pool(value: &Bound<'_, PyAny>) -> PyResult<EvmV3V4Pool> {
        let f = fields(value, "an EVM V3/V4 pool", 7)?;
        let ticks = items(&f[2], "ticks", MC_MAX_TICKS)?
            .iter()
            .map(|t| {
                let t = fields(t, "a tick", 2)?;
                Ok(EvmTick {
                    sqrt_price_x96: int_u128(&t[0], "tick sqrt_price_x96")?,
                    liquidity_net: int_i128(&t[1], "tick liquidity_net")?,
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        Ok(EvmV3V4Pool {
            sqrt_price_x96: int_u128(&f[0], "sqrt_price_x96")?,
            liquidity: int_u128(&f[1], "liquidity")?,
            ticks,
            zero_for_one: flag(&f[3], "zero_for_one")?,
            fee_ppm: int_u32(&f[4], "fee_ppm")?,
            hook_fee_ppm: int_u32(&f[5], "hook_fee_ppm")?,
            sqrt_price_limit_x96: int_u128(&f[6], "sqrt_price_limit_x96")?,
        })
    }

    fn curve_pool(value: &Bound<'_, PyAny>) -> PyResult<CurveStableSwapPool> {
        let f = fields(value, "a Curve StableSwap pool", 8)?;
        let balances = items(&f[0], "balances", MC_MAX_COINS)?
            .iter()
            .map(|v| int_u128(v, "balance"))
            .collect::<PyResult<Vec<_>>>()?;
        let precision_multipliers = items(&f[1], "precision_multipliers", MC_MAX_COINS)?
            .iter()
            .map(|v| int_u128(v, "precision_multiplier"))
            .collect::<PyResult<Vec<_>>>()?;
        Ok(CurveStableSwapPool {
            balances,
            precision_multipliers,
            coin_in: int_u32(&f[2], "coin_in")? as usize,
            coin_out: int_u32(&f[3], "coin_out")? as usize,
            a_precise: int_u64(&f[4], "a_precise")?,
            fee_ppm: int_u32(&f[5], "fee_ppm")?,
            offpeg_fee_multiplier_ppm: int_u32(&f[6], "offpeg_fee_multiplier_ppm")?,
            max_iterations: int_u32(&f[7], "max_iterations")?,
        })
    }

    fn woofi_pool(value: &Bound<'_, PyAny>) -> PyResult<WoofiPmmPool> {
        let f = fields(value, "a WOOFi PMM pool", 12)?;
        Ok(WoofiPmmPool {
            oracle_price_e18: int_u128(&f[0], "oracle_price_e18")?,
            spread_e18: int_u128(&f[1], "spread_e18")?,
            coeff_e18: int_u128(&f[2], "coeff_e18")?,
            max_gamma_e18: int_u128(&f[3], "max_gamma_e18")?,
            max_notional_swap: int_u128(&f[4], "max_notional_swap")?,
            base_reserve: int_u128(&f[5], "base_reserve")?,
            quote_reserve: int_u128(&f[6], "quote_reserve")?,
            fee_rate_1e5: int_u32(&f[7], "fee_rate_1e5")?,
            sell_base: flag(&f[8], "sell_base")?,
            clock_unix_ts: int_i64(&f[9], "clock_unix_ts")?,
            oracle_timestamp: int_i64(&f[10], "oracle_timestamp")?,
            max_oracle_age_secs: int_u64(&f[11], "max_oracle_age_secs")?,
        })
    }

    fn deepbook_pool(value: &Bound<'_, PyAny>) -> PyResult<DeepBookClobPool> {
        let f = fields(value, "a DeepBook CLOB pool", 5)?;
        let levels = items(&f[0], "levels", MC_MAX_LEVELS)?
            .iter()
            .map(|l| {
                let l = fields(l, "a level", 2)?;
                Ok(ClobLevel {
                    price_q64: int_u128(&l[0], "level price_q64")?,
                    qty: int_u128(&l[1], "level qty")?,
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        Ok(DeepBookClobPool {
            levels,
            sell_base: flag(&f[1], "sell_base")?,
            taker_fee_ppm: int_u32(&f[2], "taker_fee_ppm")?,
            lot_size: int_u128(&f[3], "lot_size")?,
            min_size: int_u128(&f[4], "min_size")?,
        })
    }

    fn hop(value: &Bound<'_, PyAny>) -> PyResult<MultiChainHop> {
        let f = fields(value, "a hop", 2)?;
        let kind: String = f[0].extract().map_err(|_| PyTypeError::new_err("a hop's kind must be text"))?;
        match kind.as_str() {
            "evm_v3_v4" => Ok(MultiChainHop::EvmV3V4(evm_v3_v4_pool(&f[1])?)),
            "curve_stableswap" => Ok(MultiChainHop::CurveStableswap(curve_pool(&f[1])?)),
            "woofi_pmm" => Ok(MultiChainHop::WoofiPmm(woofi_pool(&f[1])?)),
            "sui_deepbook_clob" => Ok(MultiChainHop::SuiDeepbookClob(deepbook_pool(&f[1])?)),
            _ => Err(PyValueError::new_err(
                "a hop's kind is evm_v3_v4, curve_stableswap, woofi_pmm or sui_deepbook_clob",
            )),
        }
    }

    /// (amount_in_used, fee, hook_fee, amount_out, sqrt_price_end_x96, liquidity_end, ticks_crossed, exhausted).
    #[pyfunction]
    pub fn mc_evm_v3_v4_quote(
        amount_in: &Bound<'_, PyAny>,
        pool: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u128, u128, u128, u128, u32, bool)> {
        let (amount, pool) = (int_u128(amount_in, "amount_in")?, evm_v3_v4_pool(pool)?);
        let q = super::evm_v3_v4_quote(&pool, amount).map_err(refusal)?;
        Ok((
            q.amount_in_used,
            q.fee,
            q.hook_fee,
            q.amount_out,
            q.sqrt_price_end_x96,
            q.liquidity_end,
            q.ticks_crossed,
            q.exhausted,
        ))
    }

    /// (amount_out, fee, effective_fee_ppm, d_invariant, iterations_d, iterations_y).
    #[pyfunction]
    pub fn mc_curve_stableswap_quote(
        amount_in: &Bound<'_, PyAny>,
        pool: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u32, u128, u32, u32)> {
        let (amount, pool) = (int_u128(amount_in, "amount_in")?, curve_pool(pool)?);
        let q = super::curve_stableswap_quote(&pool, amount).map_err(refusal)?;
        Ok((q.amount_out, q.fee, q.effective_fee_ppm, q.d_invariant, q.iterations_d, q.iterations_y))
    }

    /// (quote_notional, fee, amount_out, gamma_e18, effective_factor_e18).
    #[pyfunction]
    pub fn mc_woofi_pmm_quote(
        amount_in: &Bound<'_, PyAny>,
        pool: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u128, u128, u128)> {
        let (amount, pool) = (int_u128(amount_in, "amount_in")?, woofi_pool(pool)?);
        let q = super::woofi_pmm_quote(&pool, amount).map_err(refusal)?;
        Ok((q.quote_notional, q.fee, q.amount_out, q.gamma_e18, q.effective_factor_e18))
    }

    /// (amount_in_used, fee, amount_out, levels_used, last_price_q64, exhausted).
    #[pyfunction]
    pub fn mc_sui_deepbook_clob_quote(
        amount_in: &Bound<'_, PyAny>,
        pool: &Bound<'_, PyAny>,
    ) -> PyResult<(u128, u128, u128, u32, u128, bool)> {
        let (amount, pool) = (int_u128(amount_in, "amount_in")?, deepbook_pool(pool)?);
        let q = super::sui_deepbook_clob_quote(&pool, amount).map_err(refusal)?;
        Ok((q.amount_in_used, q.fee, q.amount_out, q.levels_used, q.last_price_q64, q.exhausted))
    }

    /// (borrow, amount_out, flash_fee, profit, evaluations).
    #[pyfunction]
    pub fn mc_optimal_multichain_cycle_borrow(
        hops: &Bound<'_, PyAny>,
        flash_fee_num: &Bound<'_, PyAny>,
        flash_fee_den: &Bound<'_, PyAny>,
        borrow_min: &Bound<'_, PyAny>,
        borrow_max: &Bound<'_, PyAny>,
    ) -> PyResult<(u64, u128, u128, i128, u32)> {
        let hops = items(hops, "hops", MC_MAX_HOPS)?.iter().map(hop).collect::<PyResult<Vec<_>>>()?;
        let r = super::optimal_multichain_cycle_borrow(
            &hops,
            int_u64(flash_fee_num, "flash_fee_num")?,
            int_u64(flash_fee_den, "flash_fee_den")?,
            int_u64(borrow_min, "borrow_min")?,
            int_u64(borrow_max, "borrow_max")?,
        )
        .map_err(refusal)?;
        Ok((r.borrow, r.amount_out, r.flash_fee, r.profit, r.evaluations))
    }

    #[pyfunction]
    pub fn multichain_amm_contract() -> String {
        super::contract()
    }

    /// Called from py.rs's module initialiser.
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(mc_evm_v3_v4_quote, m)?)?;
        m.add_function(wrap_pyfunction!(mc_curve_stableswap_quote, m)?)?;
        m.add_function(wrap_pyfunction!(mc_woofi_pmm_quote, m)?)?;
        m.add_function(wrap_pyfunction!(mc_sui_deepbook_clob_quote, m)?)?;
        m.add_function(wrap_pyfunction!(mc_optimal_multichain_cycle_borrow, m)?)?;
        m.add_function(wrap_pyfunction!(multichain_amm_contract, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    const Q64: u128 = 1 << 64;
    const Q96: u128 = 1 << 96;
    const E18: u128 = MC_WOOFI_SCALE;

    fn u512_mul_check(a: U512, b: U512) -> Option<U512> {
        let mut out = [0u64; 8];
        for i in 0..8 {
            if a.0[i] == 0 {
                continue;
            }
            let mut carry: u128 = 0;
            for j in 0..8 {
                let prod = (a.0[i] as u128) * (b.0[j] as u128) + carry;
                if i + j >= 8 {
                    if prod != 0 {
                        return None;
                    }
                    carry = 0;
                } else {
                    let sum = prod + (out[i + j] as u128);
                    out[i + j] = sum as u64;
                    carry = sum >> 64;
                }
            }
            let mut idx = i + 8;
            while carry != 0 {
                if idx >= 8 {
                    return None;
                }
                let sum = (out[idx] as u128) + carry;
                out[idx] = sum as u64;
                carry = sum >> 64;
                idx += 1;
            }
        }
        Some(U512(out))
    }

    // ------------------------------------------------------------------------------------------- U512 arithmetic
    #[test]
    fn u512_div_rem_golden_and_knuth_addback() {
        assert_eq!(U512::div_rem(U512::from_u128(100), U512::ZERO), None);
        assert_eq!(U512::div_rem(U512::from_u128(5), U512::from_u128(7)), Some((U512::ZERO, U512::from_u128(5))));
        let max = U512([u64::MAX; 8]);
        assert_eq!(U512::div_rem(max, max), Some((U512([1, 0, 0, 0, 0, 0, 0, 0]), U512::ZERO)));
        assert_eq!(U512::div_rem(max, U512::from_u128(1)), Some((max, U512::ZERO)));
        let v = U512([u64::MAX, u64::MAX, 1u64 << 63, 0, 0, 0, 0, 0]);
        let n = U512([0, 0, u64::MAX - 1, (1u64 << 63) - 1, 0, 0, 0, 0]);
        let (q, r) = U512::div_rem(n, v).unwrap();
        assert!(r < v);
        assert_eq!(u512_mul_check(q, v).unwrap().checked_add(r), Some(n));
        let v2 = U512([u64::MAX, 0, 1u64 << 63, 0, 0, 0, 0, 0]);
        let n2 = U512([0, u64::MAX, u64::MAX - 1, 1u64 << 63, 0, 0, 0, 0]);
        let (q2, r2) = U512::div_rem(n2, v2).unwrap();
        assert!(r2 < v2);
        assert_eq!(u512_mul_check(q2, v2).unwrap().checked_add(r2), Some(n2));
    }

    fn u512_strat() -> impl Strategy<Value = U512> {
        (prop::array::uniform8(any::<u64>()), 1usize..=8).prop_map(|(mut a, len)| {
            for limb in &mut a[len..] {
                *limb = 0;
            }
            U512(a)
        })
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(3000))]

        #[test]
        fn u512_div_rem_is_exact(n in u512_strat(), d in u512_strat()) {
            prop_assume!(d != U512::ZERO);
            let (q, r) = U512::div_rem(n, d).unwrap();
            prop_assert!(r < d);
            prop_assert_eq!(u512_mul_check(q, d).and_then(|v| v.checked_add(r)), Some(n));
        }
    }

    // ------------------------------------------------------------------------------------------- 1. EVM V3/V4
    fn evm(s: u128, l: u128, ticks: &[(u128, i128)], zfo: bool, fee: u32, hook_fee: u32, limit: u128) -> EvmV3V4Pool {
        EvmV3V4Pool {
            sqrt_price_x96: s,
            liquidity: l,
            ticks: ticks.iter().map(|&(p, n)| EvmTick { sqrt_price_x96: p, liquidity_net: n }).collect(),
            zero_for_one: zfo,
            fee_ppm: fee,
            hook_fee_ppm: hook_fee,
            sqrt_price_limit_x96: limit,
        }
    }

    #[test]
    fn evm_v3_v4_golden_and_gaps() {
        let q = evm_v3_v4_quote(&evm(Q96, Q96, &[], false, 0, 0, MC_MAX_SQRT_PRICE_X96), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.hook_fee, q.amount_out, q.sqrt_price_end_x96, q.exhausted), (1_000, 0, 0, 999, Q96 + 1_000, false));
        let q = evm_v3_v4_quote(&evm(Q96, Q96, &[], true, 0, 0, MC_MIN_SQRT_PRICE_X96), 1_000).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.sqrt_price_end_x96), (1_000, 0, 999, Q96 - 999));
        let q = evm_v3_v4_quote(&evm(Q96, Q96, &[], false, 3_000, 1_000, MC_MAX_SQRT_PRICE_X96), 10_000).unwrap();
        assert_eq!((q.fee, q.hook_fee, q.amount_out, q.sqrt_price_end_x96), (40, 10, 9_959, Q96 + 9_960));
        let gap_up = evm(Q96, Q96, &[(Q96 + 100, -(Q96 as i128)), (Q96 + 200, Q96 as i128)], false, 0, 0, MC_MAX_SQRT_PRICE_X96);
        let q = evm_v3_v4_quote(&gap_up, 1_000).unwrap();
        let tail = evm_v3_v4_quote(&evm(Q96 + 200, Q96, &[], false, 0, 0, MC_MAX_SQRT_PRICE_X96), 900).unwrap();
        assert_eq!((q.amount_in_used, q.ticks_crossed, q.liquidity_end, q.sqrt_price_end_x96, q.exhausted), (1_000, 2, Q96, Q96 + 1_100, false));
        assert_eq!(q.amount_out, 99 + tail.amount_out);
        assert_eq!(evm_v3_v4_quote(&evm(Q96, 0, &[], false, 0, 0, MC_MAX_SQRT_PRICE_X96), 1), Err(AmmError::ZeroLiquidity));
        assert_eq!(evm_v3_v4_quote(&evm(Q96, Q96, &[(Q96 + 10, -(Q96 as i128))], false, 0, 0, MC_MAX_SQRT_PRICE_X96), 1_000), Err(AmmError::ZeroLiquidity));
        let ex = evm_v3_v4_quote(&evm(Q96, Q96, &[], false, 0, 0, Q96 + 100), 1_000).unwrap();
        assert_eq!((ex.exhausted, ex.amount_in_used, ex.sqrt_price_end_x96, ex.amount_out), (true, 100, Q96 + 100, 99));
        let wei_in: u128 = 100 * E18;
        let q_wei = evm_v3_v4_quote(&evm(Q96, 10_000_000 * E18, &[], true, 500, 100, MC_MIN_SQRT_PRICE_X96), wei_in).unwrap();
        assert!(q_wei.amount_out > 0 && q_wei.amount_out < wei_in && !q_wei.exhausted);
    }

    // ------------------------------------------------------------------------------------------- 2. Curve StableSwap-NG
    fn curve(balances: &[u128], i: usize, j: usize, a_precise: u64, fee_ppm: u32, offpeg: u32) -> CurveStableSwapPool {
        CurveStableSwapPool {
            balances: balances.to_vec(),
            precision_multipliers: vec![1; balances.len()],
            coin_in: i,
            coin_out: j,
            a_precise,
            fee_ppm,
            offpeg_fee_multiplier_ppm: offpeg,
            max_iterations: MC_CURVE_MAX_ITERATIONS,
        }
    }

    #[test]
    fn curve_stableswap_ng_opus_repro_and_golden() {
        // Opus 5.5 exact StableSwap-NG repro pool (A = 5 -> a_precise = 500, original index order D_P / N^N)
        let repro = curve(
            &[843_082_742_230_378_880, 39_025_873_431_710_600, 153_759_372_863_407_136],
            2,
            0,
            500,
            400,
            0,
        );
        let q_repro = curve_stableswap_quote(&repro, 153_759_372_863_407_136).unwrap();
        assert_eq!(q_repro.d_invariant, 844_226_715_902_994_491);
        assert!(q_repro.amount_out <= 230_859_004_704_569_096, "over-quoted NG: {}", q_repro.amount_out);
        assert_eq!(q_repro.amount_out, 230_859_004_704_569_095);

        // Balanced 2-pool (1M / 1M at 18 dec = 10^24 each), A = 200 -> a_precise = 20_000, fee = 400 ppm
        let b = 1_000_000u128 * E18;
        let q = curve_stableswap_quote(&curve(&[b, b], 0, 1, 20_000, 400, 0), 1_000 * E18).unwrap();
        assert!(q.amount_out > 999 * E18 && q.amount_out < 1_000 * E18);
        assert_eq!(q.effective_fee_ppm, 400);
        assert_eq!(q.d_invariant, 2 * b);
        assert!(q.iterations_d <= 2 && q.iterations_y <= 10);

        // Off-peg dynamic fee raises effective_fee_ppm on imbalanced pool
        let imb = curve(&[b, b / 10], 0, 1, 10_000, 400, 5_000_000);
        let q_off = curve_stableswap_quote(&imb, 1_000 * E18).unwrap();
        assert!(q_off.effective_fee_ppm > 400 && q_off.effective_fee_ppm <= 2_000);
        let q_stat = curve_stableswap_quote(&curve(&[b, b / 10], 0, 1, 10_000, 400, 0), 1_000 * E18).unwrap();
        assert!(q_off.amount_out < q_stat.amount_out);

        // 3-coin and 4-coin pools preserve D invariant
        for n in [3usize, 4] {
            let bals = vec![10_000_000u128; n];
            let p = curve(&bals, 0, n - 1, 10_000, 0, 0);
            let qn = curve_stableswap_quote(&p, 500_000).unwrap();
            let mut post = bals.clone();
            post[0] += 500_000;
            post[n - 1] -= qn.amount_out;
            let (d_post, _) = curve_get_d(&post, 10_000, MC_CURVE_MAX_ITERATIONS).unwrap();
            assert!(d_post >= qn.d_invariant, "invariant dropped: {d_post} < {}", qn.d_invariant);
        }

        // Fail-closed non-convergence and invalid a_precise / coin counts
        let mut tight = curve(&[1_000_000_000_000, 1_000], 0, 1, 10_000, 0, 0);
        tight.max_iterations = 1;
        assert_eq!(curve_stableswap_quote(&tight, 100), Err(AmmError::NonConvergence));
        assert!(matches!(curve_stableswap_quote(&curve(&[100, 100], 0, 1, 0, 0, 0), 1), Err(AmmError::Invalid(_))));
        assert!(matches!(curve_stableswap_quote(&curve(&[100, 100], 0, 1, 49, 0, 0), 1), Err(AmmError::Invalid(_))));
        assert!(matches!(curve_stableswap_quote(&curve(&[100, 100], 0, 1, MC_CURVE_MAX_A_PRECISE + 1, 0, 0), 1), Err(AmmError::Invalid(_))));
        assert!(matches!(curve_stableswap_quote(&curve(&[100], 0, 0, 1_000, 0, 0), 1), Err(AmmError::Invalid(_))));
        assert!(matches!(curve_stableswap_quote(&curve(&[100; 5], 0, 1, 1_000, 0, 0), 1), Err(AmmError::Invalid(_))));
    }

    // ------------------------------------------------------------------------------------------- 3. WOOFi WooPPV2 sPMM v2
    fn woofi(
        price: u128,
        spread_e18: u128,
        coeff_e18: u128,
        max_gamma_e18: u128,
        max_notional_swap: u128,
        base_r: u128,
        quote_r: u128,
        fee_rate_1e5: u32,
        sell_base: bool,
    ) -> WoofiPmmPool {
        WoofiPmmPool {
            oracle_price_e18: price,
            spread_e18,
            coeff_e18,
            max_gamma_e18,
            max_notional_swap,
            base_reserve: base_r,
            quote_reserve: quote_r,
            fee_rate_1e5,
            sell_base,
            clock_unix_ts: 1_010,
            oracle_timestamp: 1_000,
            max_oracle_age_secs: 30,
        }
    }

    #[test]
    fn woofi_pmm_exact_wooppv2_and_fail_closed() {
        // WooPPV2 sellBase: price = 2.0e18, spread = 0.001e18 (10 bps), coeff = 1e12 (so gamma on 2000 = ceil(1e12*2000/1e18) = 1),
        // or 18-dec tokens: sell 1000e18 base @ 2.0e18 -> quote_notional = 2000e18, coeff = 5e11 -> gamma = 1e15 (10 bps)
        // fee_rate_1e5 = 25 (2.5 bps) on gross quote output!
        let p = woofi(2 * E18, E18 / 1_000, 500_000_000_000, E18 / 10, 100_000 * E18, 100_000 * E18, 1_000_000 * E18, 25, true);
        let q = woofi_pmm_quote(&p, 1_000 * E18).unwrap();
        // quote_notional = 2000e18; gamma = 5e11 * 2000e18 / 1e18 = 1e15; spread = 1e15 -> factor = 0.998e18
        // quote_gross = 2000e18 * 0.998 = 1996e18; fee = ceil(1996e18 * 25 / 100_000) = 0.499e18
        assert_eq!(q.quote_notional, 2_000 * E18);
        assert_eq!(q.gamma_e18, E18 / 1_000);
        assert_eq!(q.effective_factor_e18, E18 - 2 * (E18 / 1_000));
        assert_eq!(q.fee, 499_000_000_000_000_000);
        assert_eq!(q.amount_out, 1_996 * E18 - 499_000_000_000_000_000);
        // Changing quote_reserve does NOT alter gamma (NO division by quote_reserve!)
        let mut p_big_res = p.clone();
        p_big_res.quote_reserve = 100_000_000 * E18;
        assert_eq!(woofi_pmm_quote(&p_big_res, 1_000 * E18).unwrap(), q);

        // sellQuote: quote-leg fee taken FIRST on quote input!
        let pq = woofi(2 * E18, E18 / 1_000, 500_000_000_000, E18 / 10, 100_000 * E18, 100_000 * E18, 1_000_000 * E18, 25, false);
        let qq = woofi_pmm_quote(&pq, 2_000 * E18).unwrap();
        assert_eq!(qq.fee, 500_000_000_000_000_000); // ceil(2000e18 * 25 / 100_000) = 0.5e18
        assert_eq!(qq.quote_notional, 2_000 * E18 - 500_000_000_000_000_000);
        assert!(qq.amount_out > 997 * E18 && qq.amount_out < 998 * E18);

        // Fail-closed: stale oracle, clock skew, zero oracle, max_notional_swap, max_gamma_e18, reserve cap
        let mut stale = p.clone();
        stale.clock_unix_ts = 1_031;
        assert_eq!(woofi_pmm_quote(&stale, E18), Err(AmmError::StaleOracle));
        let mut skew = p.clone();
        skew.clock_unix_ts = 999;
        assert!(matches!(woofi_pmm_quote(&skew, E18), Err(AmmError::Invalid(_))));
        let mut zero_px = p.clone();
        zero_px.oracle_price_e18 = 0;
        assert!(matches!(woofi_pmm_quote(&zero_px, E18), Err(AmmError::Invalid(_))));
        let mut cap_notional = p.clone();
        cap_notional.max_notional_swap = 1_000 * E18;
        assert_eq!(woofi_pmm_quote(&cap_notional, 1_000 * E18), Err(AmmError::NotionalCapExceeded));
        let mut cap_gamma = p.clone();
        cap_gamma.max_gamma_e18 = E18 / 2_000; // 5 bps < 10 bps
        assert_eq!(woofi_pmm_quote(&cap_gamma, 1_000 * E18), Err(AmmError::MaxGammaExceeded));
        let mut tight_res = p.clone();
        tight_res.quote_reserve = 1_000 * E18;
        assert_eq!(woofi_pmm_quote(&tight_res, 1_000 * E18), Err(AmmError::InsufficientReserve));
    }

    // ------------------------------------------------------------------------------------------- 4. Sui DeepBook V3 CLOB
    fn clob(levels: &[(u128, u128)], sell_base: bool, fee_ppm: u32, lot_size: u128, min_size: u128) -> DeepBookClobPool {
        DeepBookClobPool {
            levels: levels.iter().map(|&(p, q)| ClobLevel { price_q64: p, qty: q }).collect(),
            sell_base,
            taker_fee_ppm: fee_ppm,
            lot_size,
            min_size,
        }
    }

    #[test]
    fn sui_deepbook_clob_lot_size_min_size_and_ordering() {
        // lot_size = 10, min_size = 20: selling 55 base floors to 50 base (5 lots), leaving 5 dust unspent!
        let q = sui_deepbook_clob_quote(&clob(&[(2 * Q64, 100)], true, 0, 10, 20), 55).unwrap();
        assert_eq!((q.amount_in_used, q.fee, q.amount_out, q.levels_used, q.exhausted), (50, 0, 100, 1, false));
        // Below min_size (15 base -> 10 base < 20 min_size) fails closed!
        assert_eq!(sui_deepbook_clob_quote(&clob(&[(2 * Q64, 100)], true, 0, 10, 20), 15), Err(AmmError::BelowMinSize));
        // Buying base with quote (asks ascending): lot_size = 10, min_size = 20, 115 quote @ price 2 -> raw 57 -> floors to 50 base, uses 100 quote!
        let qa = sui_deepbook_clob_quote(&clob(&[(2 * Q64, 100), (4 * Q64, 100)], false, 0, 10, 20), 115).unwrap();
        assert_eq!((qa.amount_in_used, qa.amount_out, qa.levels_used, qa.exhausted), (100, 50, 1, false));
        // Quote too small to buy min_size (35 quote @ price 2 -> raw 17 -> floors to 10 < 20) fails closed!
        assert_eq!(sui_deepbook_clob_quote(&clob(&[(2 * Q64, 100)], false, 0, 10, 20), 35), Err(AmmError::BelowMinSize));
        // Buy side (sell_base=false) exhausting a thin book below min_size MUST fail closed (DeepBook V3 pool.move::swap_exact_quantity)
        assert_eq!(
            sui_deepbook_clob_quote(&clob(&[(Q64, 3_000)], false, 0, 1_000, 100_000), 1_000_000_000_000_000),
            Err(AmmError::BelowMinSize)
        );
        // Sell side (sell_base=true) exhausting a thin book when order met min_size still succeeds as exhausted partial fill
        let q_ex_sell = sui_deepbook_clob_quote(&clob(&[(Q64, 3_000)], true, 0, 1_000, 100_000), 200_000).unwrap();
        assert_eq!((q_ex_sell.amount_in_used, q_ex_sell.fee, q_ex_sell.amount_out, q_ex_sell.exhausted), (3_000, 0, 3_000, true));
        // Level qty not multiple of lot_size refused
        assert!(matches!(sui_deepbook_clob_quote(&clob(&[(Q64, 15)], true, 0, 10, 10), 20), Err(AmmError::Invalid(_))));
        // Exhaust book: sell 200 base into 100 @ 1.0 with 1000 ppm -> max_fee = 1, used = 101, out = 100, exhausted = true
        let qx = sui_deepbook_clob_quote(&clob(&[(Q64, 100)], true, 1_000, 1, 1), 200).unwrap();
        assert_eq!((qx.amount_in_used, qx.fee, qx.amount_out, qx.exhausted), (101, 1, 100, true));
        // Wrong ordering refused
        assert!(sui_deepbook_clob_quote(&clob(&[(Q64, 10), (2 * Q64, 10)], true, 0, 1, 1), 5).is_err());
        assert!(sui_deepbook_clob_quote(&clob(&[(2 * Q64, 10), (Q64, 10)], false, 0, 1, 1), 5).is_err());
        assert!(sui_deepbook_clob_quote(&clob(&[(Q64, 10), (Q64, 10)], true, 0, 1, 1), 5).is_err());
    }

    // ------------------------------------------------------------------------------------------- 5. Unified Multi-Chain Cycle
    #[test]
    fn multichain_cycle_step_clamp_widths_and_u64_max_budget() {
        let step = |w: u64| ((w as u128 * MC_GOLDEN_NUM / MC_GOLDEN_DEN) as u64).max(w / 2 + 1);
        for w in (MC_SEARCH_BRUTE_WIDTH + 1..=1_000).chain([u64::MAX / 2, u64::MAX - 1, u64::MAX]) {
            let s = step(w);
            let (x1, x2) = (w - s, s);
            assert!(0 < x1 && x1 < x2 && x2 < w, "w={w}, x1={x1}, x2={x2}");
            assert!(4 * x1 as u128 >= w as u128 && 4 * x2 as u128 <= 3 * w as u128);
        }
        let hops_bound = [
            MultiChainHop::SuiDeepbookClob(clob(&[(2 * Q64, 1_000_000)], true, 0, 1, 1)),
            MultiChainHop::CurveStableswap(curve(&[1_000_000_000, 1_000_000_000], 0, 1, 20_000, 0, 0)),
        ];
        for hi in [6u64, 8, 11] {
            let r = optimal_multichain_cycle_borrow(&hops_bound, 0, 1, 0, hi).unwrap();
            assert_eq!(r.borrow, hi, "hi={hi}");
            assert!(r.profit > 0);
        }
        for peak in [8u64, 11] {
            let hops_ex = [
                MultiChainHop::SuiDeepbookClob(clob(&[(2 * Q64, peak as u128)], true, 0, 1, 1)),
                MultiChainHop::CurveStableswap(curve(&[1_000_000_000_000, 1_000_000_000_000], 0, 1, 20_000, 0, 0)),
            ];
            let r = optimal_multichain_cycle_borrow(&hops_ex, 0, 1, 0, 1_000_000).unwrap();
            assert_eq!(r.borrow, peak, "peak={peak}");
            assert!(r.evaluations < 80);
        }
        let four_hop = [
            MultiChainHop::EvmV3V4(evm(Q96, 10_000_000_000_000_000, &[], false, 500, 0, MC_MAX_SQRT_PRICE_X96)),
            MultiChainHop::CurveStableswap(curve(&[10_000_000_000, 12_000_000_000], 0, 1, 10_000, 400, 0)),
            MultiChainHop::WoofiPmm(woofi(
                E18 + E18 / 10,
                5 * E18 / 10_000,
                50_000_000,
                E18 / 2,
                10_000_000_000,
                10_000_000_000,
                10_000_000_000,
                20,
                true,
            )),
            MultiChainHop::SuiDeepbookClob(clob(&[(Q64, 5_000_000_000), (Q64 - Q64 / 20, 5_000_000_000)], true, 500, 1, 1)),
        ];
        let r_max = optimal_multichain_cycle_borrow(&four_hop, 5, 10_000, 0, u64::MAX).unwrap();
        assert!(r_max.evaluations <= 110, "evaluations={}", r_max.evaluations);
        assert!(r_max.profit > 0 && r_max.borrow > 0);
        assert_eq!(r_max.flash_fee, ceil_div(r_max.borrow as u128 * 5, 10_000));
        assert_eq!(r_max.profit, (r_max.amount_out as i128) - (r_max.borrow as i128) - (r_max.flash_fee as i128));
    }

    #[test]
    fn evm_v3_v4_extremes_never_panic() {
        for l in [1u128, 2, Q96 - 1, Q96, u128::MAX >> 1, u128::MAX] {
            for s in [MC_MIN_SQRT_PRICE_X96, MC_MIN_SQRT_PRICE_X96 + 1, Q96, MC_MAX_SQRT_PRICE_X96 - 1, MC_MAX_SQRT_PRICE_X96] {
                for amount in [1u128, 1_000, u64::MAX as u128, 100 * E18] {
                    for (fee, hook) in [(0u32, 0u32), (1, 0), (500, 100), (999_000, 999)] {
                        if s > MC_MIN_SQRT_PRICE_X96 {
                            let _ = evm_v3_v4_quote(&evm(s, l, &[], true, fee, hook, MC_MIN_SQRT_PRICE_X96), amount);
                        }
                        if s < MC_MAX_SQRT_PRICE_X96 {
                            let _ = evm_v3_v4_quote(&evm(s, l, &[], false, fee, hook, MC_MAX_SQRT_PRICE_X96), amount);
                        }
                    }
                }
            }
        }
    }

    fn evm_strategy() -> impl Strategy<Value = (EvmV3V4Pool, u128, u128)> {
        (
            any::<bool>(),
            (1u128 << 64)..(1u128 << 116),
            1u128..(1u128 << 88),
            proptest::collection::vec((1u128..(1u128 << 70), -(1i128 << 70)..(1i128 << 70)), 0..6),
            0u32..10_000,
            0u32..2_000,
            1u128..(1u128 << 85),
            0u128..(1u128 << 72),
            0u128..1_000_000,
        )
            .prop_map(|(zfo, s, l, steps, fee, hook, span, x, dx)| {
                let mut ticks = vec![];
                let mut p = s;
                for (gap, net) in steps {
                    p = if zfo {
                        p.saturating_sub(gap).max(MC_MIN_SQRT_PRICE_X96)
                    } else {
                        p.saturating_add(gap).min(MC_MAX_SQRT_PRICE_X96)
                    };
                    if ticks.last().map_or(true, |t: &EvmTick| t.sqrt_price_x96 != p) {
                        ticks.push(EvmTick { sqrt_price_x96: p, liquidity_net: net });
                    }
                }
                let limit = if zfo {
                    s.saturating_sub(span).max(MC_MIN_SQRT_PRICE_X96)
                } else {
                    s.saturating_add(span).min(MC_MAX_SQRT_PRICE_X96)
                };
                let mut pool = evm(s, l, &[], zfo, fee, hook, limit);
                pool.ticks = ticks;
                (pool, x, dx)
            })
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(800))]

        #[test]
        fn evm_v3_v4_conserves_is_monotone_and_exhausts_cleanly((pool, x, dx) in evm_strategy()) {
            prop_assume!(evm_v3_v4_check(&pool).is_ok());
            if let (Ok(a), Ok(b)) = (evm_v3_v4_quote(&pool, x), evm_v3_v4_quote(&pool, x.saturating_add(dx))) {
                prop_assert!(a.hook_fee <= a.fee && a.fee <= a.amount_in_used && a.amount_in_used <= x);
                prop_assert_eq!(a.exhausted, a.amount_in_used < x);
                if a.exhausted {
                    prop_assert_eq!(a.sqrt_price_end_x96, pool.sqrt_price_limit_x96);
                    prop_assert_eq!((a.amount_in_used, a.amount_out, a.sqrt_price_end_x96, a.liquidity_end),
                                   (b.amount_in_used, b.amount_out, b.sqrt_price_end_x96, b.liquidity_end));
                }
                prop_assert!(b.amount_out >= a.amount_out);
                let total_fee = (pool.fee_ppm + pool.hook_fee_ppm) as u128;
                prop_assert!(U256::mul(a.fee, MC_FEE_PPM_DENOM as u128 - total_fee) >= U256::mul(a.amount_in_used - a.fee, total_fee));
            }
        }

        #[test]
        fn curve_stableswap_preserves_invariant_and_is_monotone(
            n in 2usize..=4,
            b0 in 1_000_000u128..1_000_000_000_000,
            b1 in 1_000_000u128..1_000_000_000_000,
            b2 in 1_000_000u128..1_000_000_000_000,
            b3 in 1_000_000u128..1_000_000_000_000,
            a_precise in 100u64..1_000_000,
            fee in 0u32..5_000,
            dx in 1u128..10_000_000,
            ddx in 0u128..1_000_000,
        ) {
            let bals = [b0, b1, b2, b3][..n].to_vec();
            let p = curve(&bals, 0, n - 1, a_precise, fee, 0);
            if let (Ok(q1), Ok(q2)) = (curve_stableswap_quote(&p, dx), curve_stableswap_quote(&p, dx + ddx)) {
                prop_assert!(q2.amount_out >= q1.amount_out);
                prop_assert!(q1.iterations_d <= MC_CURVE_MAX_ITERATIONS && q1.iterations_y <= MC_CURVE_MAX_ITERATIONS);
                let mut post = bals;
                post[0] += dx;
                post[n - 1] -= q1.amount_out;
                if let Ok((d_post, _)) = curve_get_d(&post, a_precise, MC_CURVE_MAX_ITERATIONS) {
                    prop_assert!(d_post >= q1.d_invariant);
                }
            }
        }

        #[test]
        fn sui_deepbook_clob_conserves_is_monotone_and_respects_lots(
            sell_base in any::<bool>(),
            lens in 1usize..=8,
            lot in prop::sample::select(vec![1u128, 10, 100]),
            lots_per_level in 1u128..10_000,
            fee in 0u32..5_000,
            x in 0u128..10_000_000,
            dx in 0u128..1_000_000,
        ) {
            let qty = lots_per_level * lot;
            let mut lvls = Vec::with_capacity(lens);
            let mut px = Q64 << 2;
            for _ in 0..lens {
                lvls.push((px, qty));
                px = if sell_base { (px * 9 / 10).max(1) } else { px * 11 / 10 };
            }
            let p = clob(&lvls, sell_base, fee, lot, lot);
            if let (Ok(a), Ok(b)) = (sui_deepbook_clob_quote(&p, x), sui_deepbook_clob_quote(&p, x + dx)) {
                prop_assert!(a.fee <= a.amount_in_used && a.amount_in_used <= x);
                prop_assert!(b.amount_out >= a.amount_out);
                if sell_base {
                    prop_assert_eq!((a.amount_in_used - a.fee) % lot, 0);
                } else {
                    prop_assert_eq!(a.amount_out % lot, 0);
                }
                if a.exhausted {
                    prop_assert_eq!(a, b);
                }
                if lvls.len() >= 2 {
                    let mut rev = p.clone();
                    rev.levels.reverse();
                    prop_assert!(sui_deepbook_clob_quote(&rev, x).is_err());
                }
            }
        }
    }

    #[test]
    fn contract_text_carries_every_rule() {
        let text = contract();
        assert!(text.starts_with(&format!("multichain_amm/{CONTRACT_VERSION};MC_Q64_SHIFT=64;MC_Q96_SHIFT=96;")), "{text}");
        assert_eq!(text.matches(';').count(), 20);
    }
}
