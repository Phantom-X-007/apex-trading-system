//! Wave 68 Track 5: native hot-path twins of the Wave 67-Max JS kernels, in exact integers only.
//!
//!   1. `curve_stableswap_ng_quote`   Curve StableSwap-NG `get_D` + `get_y` + dynamic fee `get_dy`, bit for bit with
//!                                    `stablecoin_depeg_bot/stableswap_math.mjs` `getDyDetailed` (2..=4 coins).
//!   2. `split_swap_waterfill_quote`  multi-venue split of one exact input over 1..=16 V2 / V3-V4 multi-tick / Curve pools,
//!                                    bit for bit with `univ4_fluid_bot/flashloan_optimal_sizer.mjs` `quoteSplitExit`.
//!   3. `multihop_cycle_eval_and_size` a batch of 2..=4 hop cycles: an exact rational marginal-rate pre-filter (no per-hop
//!                                    WAD truncation) and, per surviving cycle, the multi-lender flash borrow sizer bit for
//!                                    bit with `sizeFlashloan` in the same JS file; returns the single best cycle.
//!
//! Every money, price, fee and amount value is an unsigned or signed integer (`u128`, `i128`, or the fixed-width
//! [`Big`] used where JS BigInt would exceed 128 bits). There is no float type, no clock, no I/O and no network here.
//! Every malformed, overflowing or divide-by-zero input is a typed refusal (`Err(String)`), never a panic.
//!
//! The N-API ABI is a JSON string in and a JSON string out; every integer travels as a base-10 string (JSON numbers
//! are accepted only as small non-negative integers that serde reads as `u64`; floats are refused).

use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};

use serde_json::{json, Map, Value};

use crate::multichain_amm::{self, EvmTick, EvmV3V4Pool, MC_MAX_SQRT_PRICE_X96, MC_MAX_TICKS, MC_MIN_SQRT_PRICE_X96};

/// Bumped whenever an input field, a rule or a constant below changes.
pub const CONTRACT_VERSION: u32 = 4;

/// Curve StableSwap-NG constants (same names and values as `stablecoin_depeg_bot/rpc_safety.mjs`).
pub const W67_A_PRECISION: u64 = 100;
pub const W67_FEE_DENOMINATOR: u64 = 10_000_000_000;
pub const W67_MAX_ITERATIONS: u32 = 255;
pub const W67_MIN_COINS: usize = 2;
pub const W67_MAX_COINS: usize = 4;
pub const W67_MAX_A: u64 = 1_000_000;
pub const W67_MAX_AMP_PRECISE: u64 = W67_MAX_A * W67_A_PRECISION;
pub const W67_MAX_FEE_1E10: u64 = 5_000_000_000;
pub const W67_MAX_OFFPEG_1E10: u64 = 1_000 * W67_FEE_DENOMINATOR;
/// `MAX_SANE = 10^60` in `rpc_safety.mjs`: every normalized Curve balance, `dx`, `D` and `rates` entry is capped here.
pub const W67_MAX_SANE_POW10: u32 = 60;
/// Split router (`quoteSplitExit`) constants.
pub const W67_MAX_SPLIT_VENUES: usize = 16;
pub const W67_GOLDEN_NUM: u128 = 618_033_988_749;
pub const W67_GOLDEN_DEN: u128 = 1_000_000_000_000;
pub const W67_DEFAULT_GRID_POINTS: u32 = 12;
pub const W67_DEFAULT_MAX_STEPS: u32 = 28;
/// Flash sizer (`sizeFlashloan`) constants: golden-section stops at <= `W67_SCAN_WIDTH` lattice points, then scans them;
/// the branch-and-bound phase spends at most `W67_SEARCH_BUDGET` probes (splits plus their refines) per lender, splits
/// a gap only while it can beat the incumbent by eps = max(one wei, `W67_EPS_BPS` of it), explores gaps in order of
/// `bound^2 / amount_at(l)` (contract 4), and stops after `W67_STALL_SPLITS` splits without an eps gain once the open
/// gaps exceed the remaining budget.
pub const W67_SCAN_WIDTH: u128 = 8;
pub const W67_SEARCH_BUDGET: u32 = 2_048;
pub const W67_EPS_BPS: u128 = 1;
pub const W67_STALL_SPLITS: u32 = 128;
pub const W67_BPS: u128 = 10_000;
pub const W67_PPM: u128 = 1_000_000;
/// Batch limits.
pub const W67_MIN_HOPS: usize = 2;
pub const W67_MAX_HOPS: usize = 4;
pub const W67_MAX_CYCLES: usize = 256;
pub const W67_MAX_LENDERS: usize = 16;
/// Native-only bound: borrows above 2^120 raw units are refused so every signed profit fits `i128` exactly.
pub const W67_MAX_BORROW_BITS: u32 = 120;

/// Lender kinds in `sizeFlashloan`'s SOURCE_ORDER with their default fee in bps.
const LENDER_KINDS: [(&str, u128); 4] = [("UNIV4", 0), ("MORPHO", 0), ("BALANCER", 0), ("AAVE", 5)];

type R<T> = Result<T, String>;

fn refuse<T>(msg: impl Into<String>) -> R<T> {
    Err(msg.into())
}

// ------------------------------------------------------------------------------------------------ fixed-width big integers
/// Unsigned integer of at most `64 * L` bits; limbs little-endian, limbs at and above `n` are always zero.
/// Every operation that could exceed the width returns `None` (never wraps, never panics).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Big<const L: usize> {
    d: [u64; L],
    n: usize,
}

impl<const L: usize> Big<L> {
    pub const ZERO: Self = Big { d: [0; L], n: 0 };

    fn norm(mut self) -> Self {
        while self.n > 0 && self.d[self.n - 1] == 0 {
            self.n -= 1;
        }
        self
    }

    pub fn from_u64(v: u64) -> Self {
        let mut b = Self::ZERO;
        if v != 0 {
            b.d[0] = v;
            b.n = 1;
        }
        b
    }

    pub fn from_u128(v: u128) -> Self {
        let mut b = Self::ZERO;
        b.d[0] = v as u64;
        b.d[1] = (v >> 64) as u64;
        b.n = 2;
        b.norm()
    }

    pub fn is_zero(&self) -> bool {
        self.n == 0
    }

    pub fn to_u128(&self) -> Option<u128> {
        match self.n {
            0 => Some(0),
            1 => Some(self.d[0] as u128),
            2 => Some(self.d[0] as u128 | ((self.d[1] as u128) << 64)),
            _ => None,
        }
    }

    pub fn resize<const M: usize>(&self) -> Option<Big<M>> {
        if self.n > M {
            return None;
        }
        let mut b = Big::<M>::ZERO;
        b.d[..self.n].copy_from_slice(&self.d[..self.n]);
        b.n = self.n;
        Some(b)
    }

    pub fn add(&self, o: &Self) -> Option<Self> {
        let n = self.n.max(o.n);
        let mut r = Self::ZERO;
        let mut carry = 0u128;
        for i in 0..n {
            let t = self.d[i] as u128 + o.d[i] as u128 + carry;
            r.d[i] = t as u64;
            carry = t >> 64;
        }
        r.n = n;
        if carry != 0 {
            if n == L {
                return None;
            }
            r.d[n] = 1;
            r.n = n + 1;
        }
        Some(r)
    }

    pub fn add_u64(&self, v: u64) -> Option<Self> {
        self.add(&Self::from_u64(v))
    }

    pub fn sub(&self, o: &Self) -> Option<Self> {
        if *self < *o {
            return None;
        }
        let mut r = *self;
        let mut borrow = 0u64;
        for i in 0..self.n {
            let (a, b1) = r.d[i].overflowing_sub(o.d[i]);
            let (a, b2) = a.overflowing_sub(borrow);
            r.d[i] = a;
            borrow = (b1 || b2) as u64;
        }
        Some(r.norm())
    }

    /// |self - o|.
    pub fn abs_diff(&self, o: &Self) -> Self {
        if *self >= *o {
            self.sub(o).unwrap_or(Self::ZERO)
        } else {
            o.sub(self).unwrap_or(Self::ZERO)
        }
    }

    pub fn mul(&self, o: &Self) -> Option<Self> {
        if self.n == 0 || o.n == 0 {
            return Some(Self::ZERO);
        }
        if self.n + o.n > L + 1 {
            return None;
        }
        let mut r = Self::ZERO;
        for i in 0..self.n {
            let a = self.d[i] as u128;
            let mut carry = 0u128;
            for j in 0..o.n {
                let k = i + j;
                let t = a * o.d[j] as u128 + r.d[k] as u128 + carry;
                r.d[k] = t as u64;
                carry = t >> 64;
            }
            let k = i + o.n;
            if carry != 0 {
                if k >= L {
                    return None;
                }
                r.d[k] = carry as u64;
            }
        }
        r.n = (self.n + o.n).min(L);
        Some(r.norm())
    }

    pub fn mul_u64(&self, m: u64) -> Option<Self> {
        self.mul(&Self::from_u64(m))
    }

    /// (quotient, remainder) by a nonzero u64.
    pub fn divrem_u64(&self, m: u64) -> Option<(Self, u64)> {
        if m == 0 {
            return None;
        }
        let mut q = Self::ZERO;
        let mut rem = 0u128;
        for i in (0..self.n).rev() {
            let cur = (rem << 64) | self.d[i] as u128;
            q.d[i] = (cur / m as u128) as u64;
            rem = cur % m as u128;
        }
        q.n = self.n;
        Some((q.norm(), rem as u64))
    }

    /// Knuth algorithm D. `None` on a zero divisor, or when a multi-limb dividend fills all `L` limbs (the normalized
    /// dividend needs one spare limb; that top limb is the refusal margin of every width used here).
    pub fn divrem(&self, v: &Self) -> Option<(Self, Self)> {
        if v.n == 0 {
            return None;
        }
        if *self < *v {
            return Some((Self::ZERO, *self));
        }
        if v.n == 1 {
            let (q, r) = self.divrem_u64(v.d[0])?;
            return Some((q, Self::from_u64(r)));
        }
        if self.n >= L {
            return None;
        }
        let (m, n) = (self.n, v.n);
        let s = v.d[n - 1].leading_zeros();
        let shl = |hi: u64, lo: u64| -> u64 {
            if s == 0 {
                hi
            } else {
                (hi << s) | (lo >> (64 - s))
            }
        };
        let mut vn = [0u64; L];
        for i in (1..n).rev() {
            vn[i] = shl(v.d[i], v.d[i - 1]);
        }
        vn[0] = v.d[0] << s;
        let mut un = [0u64; L];
        un[m] = if s == 0 { 0 } else { self.d[m - 1] >> (64 - s) };
        for i in (1..m).rev() {
            un[i] = shl(self.d[i], self.d[i - 1]);
        }
        un[0] = self.d[0] << s;
        const B: u128 = 1u128 << 64;
        let mut q = Self::ZERO;
        let vtop = vn[n - 1] as u128;
        let vsec = vn[n - 2] as u128;
        for j in (0..=(m - n)).rev() {
            let num = ((un[j + n] as u128) << 64) | un[j + n - 1] as u128;
            let mut qhat = num / vtop;
            let mut rhat = num % vtop;
            while qhat >= B || qhat * vsec > ((rhat << 64) | un[j + n - 2] as u128) {
                qhat -= 1;
                rhat += vtop;
                if rhat >= B {
                    break;
                }
            }
            let mut borrow: i128 = 0;
            for i in 0..n {
                let p = qhat * vn[i] as u128;
                let t = un[i + j] as i128 - borrow - (p & 0xFFFF_FFFF_FFFF_FFFF) as i128;
                un[i + j] = t as u64;
                borrow = (p >> 64) as i128 - (t >> 64);
            }
            let t = un[j + n] as i128 - borrow;
            un[j + n] = t as u64;
            let mut qj = qhat as u64;
            if t < 0 {
                qj = qj.wrapping_sub(1);
                let mut carry = 0u128;
                for i in 0..n {
                    let t2 = un[i + j] as u128 + vn[i] as u128 + carry;
                    un[i + j] = t2 as u64;
                    carry = t2 >> 64;
                }
                un[j + n] = un[j + n].wrapping_add(carry as u64);
            }
            q.d[j] = qj;
        }
        q.n = m - n + 1;
        let mut r = Self::ZERO;
        for i in 0..n {
            r.d[i] = if s == 0 { un[i] } else { (un[i] >> s) | (un[i + 1] << (64 - s)) };
        }
        r.n = n;
        Some((q.norm(), r.norm()))
    }

    pub fn div(&self, v: &Self) -> Option<Self> {
        self.divrem(v).map(|(q, _)| q)
    }

    pub fn pow10(e: u32) -> Option<Self> {
        let mut r = Self::from_u64(1);
        for _ in 0..e {
            r = r.mul_u64(10)?;
        }
        Some(r)
    }

    pub fn to_dec(&self) -> String {
        if self.n == 0 {
            return "0".to_string();
        }
        const CHUNK: u64 = 10_000_000_000_000_000_000;
        let mut parts: Vec<u64> = Vec::new();
        let mut cur = *self;
        while !cur.is_zero() {
            let (q, r) = cur.divrem_u64(CHUNK).unwrap_or((Self::ZERO, 0));
            parts.push(r);
            cur = q;
        }
        let mut s = parts.pop().unwrap_or(0).to_string();
        while let Some(p) = parts.pop() {
            s.push_str(&format!("{p:019}"));
        }
        s
    }

    /// Strict ASCII base-10 (no sign, no spaces); `None` if empty, malformed or wider than `L` limbs.
    pub fn parse_dec(s: &str) -> Option<Self> {
        if s.is_empty() || s.len() > 2_000 || !s.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let mut r = Self::ZERO;
        for chunk in s.as_bytes().chunks(18) {
            let mut v = 0u64;
            for b in chunk {
                v = v * 10 + (b - b'0') as u64;
            }
            r = r.mul_u64(10u64.pow(chunk.len() as u32))?.add_u64(v)?;
        }
        Some(r)
    }
}

impl<const L: usize> Ord for Big<L> {
    fn cmp(&self, o: &Self) -> Ordering {
        if self.n != o.n {
            return self.n.cmp(&o.n);
        }
        for i in (0..self.n).rev() {
            if self.d[i] != o.d[i] {
                return self.d[i].cmp(&o.d[i]);
            }
        }
        Ordering::Equal
    }
}

impl<const L: usize> PartialOrd for Big<L> {
    fn partial_cmp(&self, o: &Self) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}

/// 1792-bit Curve working width (dividends up to 1728 bits): the widest JS intermediate for 4 coins at `MAX_SANE`
/// balances is ~1,000 bits; anything wider is refused, never wrapped.
pub type C = Big<28>;
/// 384-bit helper: u128 x u128 products and the V2 `amount * (1e6 - fee) * reserveOut` numerator (<= 276 bits) all
/// stay below the 320-bit division ceiling (one spare limb for Knuth D).
type W = Big<6>;
/// 6144-bit width for the product of up to 4 hop marginal-rate rationals.
type P = Big<96>;

fn mul_div_floor(a: u128, b: u128, d: u128) -> Option<u128> {
    if d == 0 {
        return None;
    }
    if let Some(p) = a.checked_mul(b) {
        return Some(p / d);
    }
    W::from_u128(a).mul(&W::from_u128(b))?.div(&W::from_u128(d))?.to_u128()
}

fn mul_div_ceil(a: u128, b: u128, d: u128) -> Option<u128> {
    if d == 0 {
        return None;
    }
    if let Some(p) = a.checked_mul(b) {
        return Some(p / d + u128::from(p % d != 0));
    }
    let (q, r) = W::from_u128(a).mul(&W::from_u128(b))?.divrem(&W::from_u128(d))?;
    let q = q.to_u128()?;
    if r.is_zero() {
        Some(q)
    } else {
        q.checked_add(1)
    }
}

fn ceil_div(n: u128, d: u128) -> Option<u128> {
    if d == 0 {
        return None;
    }
    Some(n / d + u128::from(n % d != 0))
}

/// `MAX_SANE = 10^60` as little-endian limbs (checked against `pow10(60)` in the tests).
const MAX_SANE_LIMBS: [u64; 4] = [0x1000000000000000, 0xd762422c946590d9, 0x4f2726179a224501, 0x000000000000009f];

const fn big_from_limbs<const L: usize>(l: [u64; 4]) -> Big<L> {
    let mut d = [0u64; L];
    d[0] = l[0];
    d[1] = l[1];
    d[2] = l[2];
    d[3] = l[3];
    Big { d, n: 4 }
}

const MAX_SANE_C: C = big_from_limbs::<28>(MAX_SANE_LIMBS);

fn max_sane() -> C {
    MAX_SANE_C
}

// ------------------------------------------------------------------------------------------------ JSON helpers
fn obj<'a>(v: &'a Value, what: &str) -> R<&'a Map<String, Value>> {
    v.as_object().ok_or_else(|| format!("{what} must be an object"))
}

fn field<'a>(o: &'a Map<String, Value>, key: &str) -> Option<&'a Value> {
    match o.get(key) {
        None | Some(Value::Null) => None,
        Some(v) => Some(v),
    }
}

fn req<'a>(o: &'a Map<String, Value>, key: &str) -> R<&'a Value> {
    field(o, key).ok_or_else(|| format!("{key} is required"))
}

fn int_text(v: &Value, what: &str) -> R<String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Number(n) => match n.as_u64() {
            Some(u) => Ok(u.to_string()),
            None => match n.as_i64() {
                Some(i) => Ok(i.to_string()),
                None => refuse(format!("{what} must be an exact integer (decimal string), not a float")),
            },
        },
        _ => refuse(format!("{what} must be an integer decimal string")),
    }
}

fn as_u128(v: &Value, what: &str) -> R<u128> {
    let s = int_text(v, what)?;
    if s.is_empty() || s.len() > 39 || !s.bytes().all(|b| b.is_ascii_digit()) {
        return refuse(format!("{what} must be an unsigned base-10 integer within u128"));
    }
    s.parse::<u128>().map_err(|_| format!("{what} exceeds u128"))
}

fn as_i128(v: &Value, what: &str) -> R<i128> {
    let s = int_text(v, what)?;
    let digits = s.strip_prefix('-').unwrap_or(&s);
    if digits.is_empty() || digits.len() > 39 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return refuse(format!("{what} must be a signed base-10 integer within i128"));
    }
    s.parse::<i128>().map_err(|_| format!("{what} exceeds i128"))
}

fn as_u64(v: &Value, what: &str) -> R<u64> {
    let x = as_u128(v, what)?;
    u64::try_from(x).map_err(|_| format!("{what} exceeds u64"))
}

fn as_big(v: &Value, what: &str) -> R<C> {
    let s = int_text(v, what)?;
    C::parse_dec(&s).ok_or_else(|| format!("{what} must be an unsigned base-10 integer string"))
}

fn as_bool(v: &Value, what: &str) -> R<bool> {
    v.as_bool().ok_or_else(|| format!("{what} must be a boolean"))
}

fn as_arr<'a>(v: &'a Value, what: &str, min: usize, max: usize) -> R<&'a Vec<Value>> {
    let a = v.as_array().ok_or_else(|| format!("{what} must be an array"))?;
    if a.len() < min || a.len() > max {
        return refuse(format!("{what} must hold {min}..={max} entries"));
    }
    Ok(a)
}

fn opt_u128(o: &Map<String, Value>, key: &str, default: u128) -> R<u128> {
    field(o, key).map_or(Ok(default), |v| as_u128(v, key))
}

fn parse_root(input: &str) -> R<Value> {
    if input.len() > 8 * 1024 * 1024 {
        return refuse("input JSON exceeds 8 MiB");
    }
    serde_json::from_str(input).map_err(|e| format!("input is not valid JSON: {e}"))
}

// ------------------------------------------------------------------------------------------------ 1. Curve StableSwap-NG
/// A Curve StableSwap-NG pool in `getDyDetailed`'s view: normalized 1e18 balances `xp`, `amp = A * A_PRECISION`,
/// fee and off-peg multiplier on the 1e10 denominator, and optional `stored_rates()` for native-unit in/out.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CurveNgPool {
    pub xp: Vec<C>,
    pub amp: u64,
    pub fee1e10: u64,
    pub offpeg1e10: u64,
    pub rates: Option<Vec<C>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CurveNgQuote {
    pub dy: C,
    pub dy_before_fee: C,
    pub fee_amount: C,
    pub dynamic_fee_1e10: C,
    pub d: C,
    pub y: C,
    pub new_xp_i: C,
    pub new_xp_j: C,
    pub effective_price_wad: C,
}

fn validate_xp(xp: &[C]) -> R<C> {
    if xp.len() < W67_MIN_COINS || xp.len() > W67_MAX_COINS {
        return refuse(format!("xp must be an array of {W67_MIN_COINS}..{W67_MAX_COINS} balances"));
    }
    let cap = max_sane();
    for (k, x) in xp.iter().enumerate() {
        if x.is_zero() || *x > cap {
            return refuse(format!("xp[{k}] must be in [1, 10^60]"));
        }
    }
    Ok(C::from_u64(xp.len() as u64))
}

fn validate_amp(amp: u64) -> R<()> {
    if !(W67_A_PRECISION..=W67_MAX_AMP_PRECISE).contains(&amp) {
        return refuse("amp must be in [100, 100000000]");
    }
    Ok(())
}

const OVF: &str = "overflow: intermediate exceeds the 1792-bit Curve width";

/// Curve arithmetic error inside one width tier: `Ovf` retries the next wider tier; `Msg` is a final refusal.
enum CE {
    Ovf,
    Msg(String),
}

type CR<T> = Result<T, CE>;

fn cmsg<T>(m: impl Into<String>) -> CR<T> {
    Err(CE::Msg(m.into()))
}

trait Ov<T> {
    fn ov(self) -> CR<T>;
}

impl<T> Ov<T> for Option<T> {
    fn ov(self) -> CR<T> {
        self.ok_or(CE::Ovf)
    }
}

/// Runs `f` at 384, 768, then 1792 bits; every tier computes the identical JS BigInt values (a tier only overflows).
macro_rules! tiered {
    ($f:ident ( $($a:expr),* )) => {{
        match $f::<6>($($a),*) {
            Err(CE::Ovf) => match $f::<12>($($a),*) {
                Err(CE::Ovf) => match $f::<28>($($a),*) {
                    Err(CE::Ovf) => Err(OVF.to_string()),
                    Err(CE::Msg(m)) => Err(m),
                    Ok(v) => Ok(v),
                },
                Err(CE::Msg(m)) => Err(m),
                Ok(v) => Ok(v),
            },
            Err(CE::Msg(m)) => Err(m),
            Ok(v) => Ok(v),
        }
    }};
}

fn down<const L: usize>(v: &C) -> CR<Big<L>> {
    v.resize::<L>().ov()
}

fn up<const L: usize>(v: &Big<L>) -> C {
    v.resize::<28>().unwrap_or(C::ZERO)
}

fn down_all<const L: usize>(xp: &[C]) -> CR<Vec<Big<L>>> {
    xp.iter().map(down::<L>).collect()
}

fn get_d_t<const L: usize>(xp_c: &[C], amp: u64) -> CR<C> {
    let xp = down_all::<L>(xp_c)?;
    let n = Big::<L>::from_u64(xp.len() as u64);
    let mut s = Big::<L>::ZERO;
    for x in &xp {
        s = s.add(x).ov()?;
    }
    let a_prec = Big::<L>::from_u64(W67_A_PRECISION);
    let ann = Big::<L>::from_u64(amp).mul(&n).ov()?;
    let ann_s = ann.mul(&s).ov()?.div(&a_prec).ov()?;
    let ann_m = ann.sub(&a_prec).ov()?;
    let n1 = n.add_u64(1).ov()?;
    let one = Big::<L>::from_u64(1);
    let mut d = s;
    for _ in 0..W67_MAX_ITERATIONS {
        let mut dp = d;
        for x in &xp {
            dp = dp.mul(&d).ov()?.div(&x.mul(&n).ov()?).ov()?;
        }
        let prev = d;
        let numerator = ann_s.add(&dp.mul(&n).ov()?).ov()?.mul(&d).ov()?;
        let denominator = ann_m.mul(&d).ov()?.div(&a_prec).ov()?.add(&n1.mul(&dp).ov()?).ov()?;
        if denominator.is_zero() {
            return cmsg("computeD denominator became non-positive");
        }
        d = numerator.div(&denominator).ov()?;
        if d.abs_diff(&prev) <= one {
            return Ok(up(&d));
        }
    }
    cmsg(format!("computeD did not converge in {W67_MAX_ITERATIONS} iterations"))
}

/// Exact `get_D(_xp, _amp)` (Newton-Raphson until |D - D_prev| <= 1).
pub fn curve_get_d(xp: &[C], amp: u64) -> R<C> {
    validate_xp(xp)?;
    validate_amp(amp)?;
    tiered!(get_d_t(xp, amp))
}

fn get_y_t<const L: usize>(i: usize, j: usize, x_c: &C, xp_c: &[C], amp: u64, d_c: &C) -> CR<C> {
    let xp = down_all::<L>(xp_c)?;
    let x = down::<L>(x_c)?;
    let d = down::<L>(d_c)?;
    let n = Big::<L>::from_u64(xp.len() as u64);
    let a_prec = Big::<L>::from_u64(W67_A_PRECISION);
    let ann = Big::<L>::from_u64(amp).mul(&n).ov()?;
    let mut c = d;
    let mut s_ = Big::<L>::ZERO;
    for (k, xk) in xp.iter().enumerate() {
        let xv = if k == i {
            &x
        } else if k != j {
            xk
        } else {
            continue;
        };
        s_ = s_.add(xv).ov()?;
        c = c.mul(&d).ov()?.div(&xv.mul(&n).ov()?).ov()?;
    }
    c = c.mul(&d).ov()?.mul(&a_prec).ov()?.div(&ann.mul(&n).ov()?).ov()?;
    let b = s_.add(&d.mul(&a_prec).ov()?.div(&ann).ov()?).ov()?;
    let one = Big::<L>::from_u64(1);
    let mut y = d;
    for _ in 0..W67_MAX_ITERATIONS {
        let prev = y;
        let two_y_b = y.mul_u64(2).ov()?.add(&b).ov()?;
        if two_y_b <= d {
            return cmsg("computeY denominator became non-positive");
        }
        let denom = two_y_b.sub(&d).ov()?;
        y = y.mul(&y).ov()?.add(&c).ov()?.div(&denom).ov()?;
        if y.abs_diff(&prev) <= one {
            return Ok(up(&y));
        }
    }
    cmsg(format!("computeY did not converge in {W67_MAX_ITERATIONS} iterations"))
}

/// Exact `get_y(i, j, x, _xp, _amp, _D)`.
pub fn curve_get_y(i: usize, j: usize, x: &C, xp: &[C], amp: u64, d: &C) -> R<C> {
    validate_xp(xp)?;
    validate_amp(amp)?;
    if i >= xp.len() || j >= xp.len() {
        return refuse("coin index out of range");
    }
    if i == j {
        return refuse("coin indices i and j must differ");
    }
    let cap = max_sane();
    if x.is_zero() || *x > cap {
        return refuse("x must be in [1, 10^60]");
    }
    if d.is_zero() || *d > cap {
        return refuse("D must be in [1, 10^60]");
    }
    tiered!(get_y_t(i, j, x, xp, amp, d))
}

fn dyn_fee_t<const L: usize>(xpi_c: &C, xpj_c: &C, fee1e10: u64, offpeg1e10: u64) -> CR<C> {
    let (xpi, xpj) = (down::<L>(xpi_c)?, down::<L>(xpj_c)?);
    let fd = Big::<L>::from_u64(W67_FEE_DENOMINATOR);
    let mf = Big::<L>::from_u64(offpeg1e10).mul(&Big::<L>::from_u64(fee1e10)).ov()?;
    let sum = xpi.add(&xpj).ov()?;
    if sum.is_zero() {
        return Ok(up(&mf.div(&fd).ov()?));
    }
    let xps2 = sum.mul(&sum).ov()?;
    let denom = Big::<L>::from_u64(offpeg1e10 - W67_FEE_DENOMINATOR)
        .mul_u64(4)
        .ov()?
        .mul(&xpi)
        .ov()?
        .mul(&xpj)
        .ov()?
        .div(&xps2)
        .ov()?
        .add(&fd)
        .ov()?;
    Ok(up(&mf.div(&denom).ov()?))
}

/// Exact `_dynamic_fee(xpi, xpj, _fee, _fee_multiplier)` on the 1e10 denominator.
pub fn curve_dynamic_fee(xpi: &C, xpj: &C, fee1e10: u64, offpeg1e10: u64) -> R<C> {
    let cap = max_sane();
    if *xpi > cap || *xpj > cap {
        return refuse("dynamic fee balance exceeds 10^60");
    }
    if fee1e10 > W67_MAX_FEE_1E10 {
        return refuse("fee1e10 must be in [0, 5000000000]");
    }
    if offpeg1e10 > W67_MAX_OFFPEG_1E10 {
        return refuse("offpegFeeMultiplier must be in [0, 10^13]");
    }
    if offpeg1e10 <= W67_FEE_DENOMINATOR || fee1e10 == 0 {
        return Ok(C::from_u64(fee1e10));
    }
    tiered!(dyn_fee_t(xpi, xpj, fee1e10, offpeg1e10))
}

/// The `getDyDetailed` tail after `D` and the `dx === 0` exit, inside one width tier.
fn quote_tail_t<const L: usize>(pool: &CurveNgPool, i: usize, j: usize, dx_c: &C, d: &C) -> CR<CurveNgQuote> {
    let dx = down::<L>(dx_c)?;
    let (xi, xj) = (down::<L>(&pool.xp[i])?, down::<L>(&pool.xp[j])?);
    let fee = C::from_u64(pool.fee1e10);
    let flat = |y: C, nxi: C, nxj: C| CurveNgQuote {
        dy: C::ZERO,
        dy_before_fee: C::ZERO,
        fee_amount: C::ZERO,
        dynamic_fee_1e10: fee,
        d: *d,
        y,
        new_xp_i: nxi,
        new_xp_j: nxj,
        effective_price_wad: C::ZERO,
    };
    let wad = Big::<L>::from_u64(1_000_000_000_000_000_000);
    let dx_xp = match &pool.rates {
        Some(r) => dx.mul(&down::<L>(&r[i])?).ov()?.div(&wad).ov()?,
        None => dx,
    };
    if dx_xp.is_zero() {
        return Ok(flat(pool.xp[j], pool.xp[i], pool.xp[j]));
    }
    let x = xi.add(&dx_xp).ov()?;
    let x_c = up(&x);
    // get_y's own range checks (x, D in [1, 10^60]) are refusals, never overflow retries.
    let cap = max_sane();
    if x_c > cap {
        return cmsg("x must be in [1, 10^60]");
    }
    if d.is_zero() || *d > cap {
        return cmsg("D must be in [1, 10^60]");
    }
    let y_c = get_y_t::<L>(i, j, &x_c, &pool.xp, pool.amp, d)?;
    let y = down::<L>(&y_c)?;
    let one = Big::<L>::from_u64(1);
    if xj <= y.add(&one).ov()? {
        return Ok(flat(y_c, x_c, y_c));
    }
    let dy_before = xj.sub(&y).ov()?.sub(&one).ov()?;
    let xpi_mid = up(&xi.add(&x).ov()?.divrem_u64(2).ov()?.0);
    let xpj_mid = up(&xj.add(&y).ov()?.divrem_u64(2).ov()?.0);
    let dyn_fee_c = if pool.offpeg1e10 <= W67_FEE_DENOMINATOR || pool.fee1e10 == 0 {
        fee
    } else {
        dyn_fee_t::<L>(&xpi_mid, &xpj_mid, pool.fee1e10, pool.offpeg1e10)?
    };
    let dyn_fee = down::<L>(&dyn_fee_c)?;
    let fee_xp = dyn_fee.mul(&dy_before).ov()?.div(&Big::<L>::from_u64(W67_FEE_DENOMINATOR)).ov()?;
    let dy_net = if dy_before > fee_xp { dy_before.sub(&fee_xp).ov()? } else { Big::<L>::ZERO };
    let unrate = |v: &Big<L>| -> CR<C> {
        match &pool.rates {
            Some(r) => Ok(up(&v.mul(&wad).ov()?.div(&down::<L>(&r[j])?).ov()?)),
            None => Ok(up(v)),
        }
    };
    Ok(CurveNgQuote {
        dy: unrate(&dy_net)?,
        dy_before_fee: unrate(&dy_before)?,
        fee_amount: unrate(&fee_xp)?,
        dynamic_fee_1e10: dyn_fee_c,
        d: *d,
        y: y_c,
        new_xp_i: x_c,
        new_xp_j: y_c,
        effective_price_wad: up(&dy_net.mul(&wad).ov()?.div(&dx_xp).ov()?),
    })
}

impl CurveNgPool {
    /// Checks the pool exactly as `getDyDetailed` does for a given `(i, j)` before any arithmetic.
    fn check(&self, i: usize, j: usize) -> R<()> {
        validate_xp(&self.xp)?;
        validate_amp(self.amp)?;
        if i >= self.xp.len() || j >= self.xp.len() {
            return refuse("coin index out of range");
        }
        if i == j {
            return refuse("coin indices i and j must differ");
        }
        if self.fee1e10 > W67_MAX_FEE_1E10 {
            return refuse("fee1e10 must be in [0, 5000000000]");
        }
        if self.offpeg1e10 > W67_MAX_OFFPEG_1E10 {
            return refuse("offpegFeeMultiplier must be in [0, 10^13]");
        }
        if let Some(rates) = &self.rates {
            if rates.len() != self.xp.len() {
                return refuse("rates length must match xp length");
            }
            let cap = max_sane();
            for k in [i, j] {
                if rates[k].is_zero() || rates[k] > cap {
                    return refuse(format!("rates[{k}] must be in [1, 10^60]"));
                }
            }
        }
        Ok(())
    }

    /// Exact `getDyDetailed(i, j, dx, xp, amp, fee1e10, offpeg, { rates, D })`; `d` is an optional precomputed D.
    pub fn quote_detailed(&self, i: usize, j: usize, dx: &C, d: Option<&C>) -> R<CurveNgQuote> {
        self.check(i, j)?;
        self.quote_checked(i, j, dx, d)
    }

    /// `quote_detailed` for a pool already checked for this `(i, j)` (the split / cycle venues check once at parse).
    fn quote_checked(&self, i: usize, j: usize, dx: &C, d: Option<&C>) -> R<CurveNgQuote> {
        if *dx > max_sane() {
            return refuse("dx must be in [0, 10^60]");
        }
        let d = match d {
            Some(v) => *v,
            None => curve_get_d(&self.xp, self.amp)?,
        };
        if dx.is_zero() {
            let fee = C::from_u64(self.fee1e10);
            let (xi, xj) = (self.xp[i], self.xp[j]);
            return Ok(CurveNgQuote {
                dy: C::ZERO,
                dy_before_fee: C::ZERO,
                fee_amount: C::ZERO,
                dynamic_fee_1e10: fee,
                d,
                y: xj,
                new_xp_i: xi,
                new_xp_j: xj,
                effective_price_wad: C::ZERO,
            });
        }
        tiered!(quote_tail_t(self, i, j, dx, &d))
    }
}

fn parse_fee_1e10(o: &Map<String, Value>) -> R<u64> {
    match (field(o, "fee1e10"), field(o, "feePpm")) {
        (Some(_), Some(_)) => refuse("pass either fee1e10 or feePpm, not both"),
        (Some(v), None) => as_u64(v, "fee1e10"),
        (None, Some(v)) => {
            let ppm = as_u64(v, "feePpm")?;
            if ppm > W67_MAX_FEE_1E10 / 10_000 {
                return refuse("feePpm must be in [0, 500000]");
            }
            Ok(ppm * 10_000)
        }
        (None, None) => Ok(0),
    }
}

fn parse_amp(o: &Map<String, Value>) -> R<u64> {
    match (field(o, "amp"), field(o, "A")) {
        (Some(_), Some(_)) => refuse("pass either amp (A_precise) or A, not both"),
        (Some(v), None) => as_u64(v, "amp"),
        (None, Some(v)) => {
            let a = as_u64(v, "A")?;
            if a == 0 || a > W67_MAX_A {
                return refuse("A must be in [1, 1000000]");
            }
            Ok(a * W67_A_PRECISION)
        }
        (None, None) => refuse("amp is required"),
    }
}

fn parse_big_list(v: &Value, what: &str) -> R<Vec<C>> {
    let a = as_arr(v, what, 1, W67_MAX_COINS + 4)?;
    a.iter().enumerate().map(|(k, x)| as_big(x, &format!("{what}[{k}]"))).collect()
}

fn parse_index(o: &Map<String, Value>, key: &str) -> R<usize> {
    let v = as_u64(req(o, key)?, key)?;
    usize::try_from(v).map_err(|_| format!("{key} out of range"))
}

/// Parses `{ xp | balances, amp | A, fee1e10 | feePpm, offpegFeeMultiplier?, rates? }`.
fn parse_curve_pool(o: &Map<String, Value>) -> R<CurveNgPool> {
    let rates = field(o, "rates").map(|v| parse_big_list(v, "rates")).transpose()?;
    let xp = match (field(o, "xp"), field(o, "balances")) {
        (Some(_), Some(_)) => return refuse("pass either xp or balances, not both"),
        (Some(v), None) => parse_big_list(v, "xp")?,
        (None, Some(v)) => {
            let bal = parse_big_list(v, "balances")?;
            let r = rates.as_ref().ok_or("balances need rates (Curve stored_rates())")?;
            if r.len() != bal.len() {
                return refuse("rates length must match balances length");
            }
            let wad = C::pow10(18).ok_or(OVF)?;
            let mut xp = Vec::with_capacity(bal.len());
            for (k, b) in bal.iter().enumerate() {
                if b.is_zero() || *b > max_sane() || r[k].is_zero() || r[k] > max_sane() {
                    return refuse(format!("balances[{k}] and rates[{k}] must be in [1, 10^60]"));
                }
                xp.push(b.mul(&r[k]).ok_or(OVF)?.div(&wad).ok_or(OVF)?);
            }
            xp
        }
        (None, None) => return refuse("xp (or balances + rates) is required"),
    };
    if xp.len() < W67_MIN_COINS || xp.len() > W67_MAX_COINS {
        return refuse(format!("xp must be an array of {W67_MIN_COINS}..{W67_MAX_COINS} balances"));
    }
    Ok(CurveNgPool {
        xp,
        amp: parse_amp(o)?,
        fee1e10: parse_fee_1e10(o)?,
        offpeg1e10: field(o, "offpegFeeMultiplier").map_or(Ok(0), |v| as_u64(v, "offpegFeeMultiplier"))?,
        rates,
    })
}

/// Kernel 1 JSON entry: `{ i, j, dx, xp | balances, amp | A, fee1e10 | feePpm, offpegFeeMultiplier?, rates? }`.
pub fn curve_stableswap_ng_quote_json(input: &str) -> R<String> {
    let root = parse_root(input)?;
    let o = obj(&root, "Curve StableSwap-NG input")?;
    let pool = parse_curve_pool(o)?;
    let i = parse_index(o, "i")?;
    let j = parse_index(o, "j")?;
    let dx = as_big(req(o, "dx")?, "dx")?;
    let q = pool.quote_detailed(i, j, &dx, None)?;
    Ok(json!({
        "dy": q.dy.to_dec(),
        "dyBeforeFee": q.dy_before_fee.to_dec(),
        "feeAmount": q.fee_amount.to_dec(),
        "dynamicFee1e10": q.dynamic_fee_1e10.to_dec(),
        "D": q.d.to_dec(),
        "y": q.y.to_dec(),
        "newXpI": q.new_xp_i.to_dec(),
        "newXpJ": q.new_xp_j.to_dec(),
        "effectivePriceWad": q.effective_price_wad.to_dec(),
    })
    .to_string())
}

// ------------------------------------------------------------------------------------------------ shared venue model
/// One directed swap venue. Every quote maps an exact input to `Some(output)` or `None` (cannot fill).
#[derive(Debug, Clone)]
pub enum Venue {
    /// Uniswap V2 style x*y=k with an input-side fee in ppm.
    V2 { reserve_in: u128, reserve_out: u128, fee_ppm: u32 },
    /// Uniswap V3/V4 multi-tick (exact `multichain_amm::evm_v3_v4_quote`); `locked` = limit not beyond the price.
    V4 { pool: EvmV3V4Pool, locked: bool },
    /// Curve StableSwap-NG `get_dy(i, j)` with D precomputed (`Err` text kept: every quote then refuses).
    Curve { pool: CurveNgPool, i: usize, j: usize, d: Result<C, String> },
}

impl Venue {
    pub fn quote(&self, amount: u128) -> Option<u128> {
        if amount == 0 {
            return Some(0);
        }
        match self {
            Venue::V2 { reserve_in, reserve_out, fee_ppm } => {
                let keep = W67_PPM - *fee_ppm as u128;
                if let Some(net) = amount.checked_mul(keep) {
                    if let (Some(num), Some(den)) =
                        (net.checked_mul(*reserve_out), reserve_in.checked_mul(W67_PPM).and_then(|r| r.checked_add(net)))
                    {
                        return Some(num / den);
                    }
                }
                let net = W::from_u128(amount).mul(&W::from_u128(W67_PPM - *fee_ppm as u128))?;
                let num = net.mul(&W::from_u128(*reserve_out))?;
                let den = W::from_u128(*reserve_in).mul(&W::from_u128(W67_PPM))?.add(&net)?;
                num.div(&den)?.to_u128()
            }
            Venue::V4 { pool, locked } => {
                if *locked {
                    return None;
                }
                match multichain_amm::evm_v3_v4_quote(pool, amount) {
                    Ok(q) if !q.exhausted && q.amount_in_used == amount => Some(q.amount_out),
                    _ => None,
                }
            }
            Venue::Curve { pool, i, j, d } => {
                let d = d.as_ref().ok()?;
                let q = pool.quote_checked(*i, *j, &C::from_u128(amount), Some(d)).ok()?;
                q.dy.to_u128()
            }
        }
    }

    /// Exact marginal output/input rate at zero size as a rational `(num, den)` in raw token units.
    fn marginal_rate(&self) -> R<(P, P)> {
        let o = || "overflow: marginal-rate rational exceeds 6144 bits".to_string();
        let p = |v: u128| P::from_u128(v);
        match self {
            Venue::V2 { reserve_in, reserve_out, fee_ppm } => Ok((
                p(*reserve_out).mul(&p(W67_PPM - *fee_ppm as u128)).ok_or_else(o)?,
                p(*reserve_in).mul(&p(W67_PPM)).ok_or_else(o)?,
            )),
            Venue::V4 { pool, locked } => {
                let Some(s) = v4_first_active_sqrt(pool, *locked) else {
                    return Ok((P::ZERO, P::from_u64(1)));
                };
                let fee = (pool.fee_ppm as u128) + (pool.hook_fee_ppm as u128);
                let s2 = p(s).mul(&p(s)).ok_or_else(o)?;
                let mut q192 = P::from_u64(1);
                for _ in 0..3 {
                    q192 = q192.mul(&P::from_u128(1u128 << 64)).ok_or_else(o)?;
                }
                let keep = p(W67_PPM - fee);
                if pool.zero_for_one {
                    Ok((s2.mul(&keep).ok_or_else(o)?, q192.mul(&p(W67_PPM)).ok_or_else(o)?))
                } else {
                    Ok((q192.mul(&keep).ok_or_else(o)?, s2.mul(&p(W67_PPM)).ok_or_else(o)?))
                }
            }
            Venue::Curve { pool, i, j, d } => {
                let d = d.as_ref().map_err(|e| e.clone())?;
                let n = pool.xp.len() as u64;
                let w = |v: &C| -> R<P> { v.resize::<96>().ok_or_else(o) };
                // dy/dx = x_j (G x_i + H) / (x_i (G x_j + H)), G = amp * n^(n+1) * prod(xp), H = 100 * D^(n+1).
                let mut g = P::from_u64(pool.amp);
                for _ in 0..=n {
                    g = g.mul_u64(n).ok_or_else(o)?;
                }
                for x in &pool.xp {
                    g = g.mul(&w(x)?).ok_or_else(o)?;
                }
                let dd = w(d)?;
                let mut h = P::from_u64(W67_A_PRECISION);
                for _ in 0..=n {
                    h = h.mul(&dd).ok_or_else(o)?;
                }
                let (xi, xj) = (w(&pool.xp[*i])?, w(&pool.xp[*j])?);
                // An off-peg rebalancing swap (xp[i] < xp[j]) lowers the dynamic fee as dx grows, so the zero-size fee is
                // not a lower bound there: use the base fee (the dynamic fee's floor) to keep the pre-filter a sound upper
                // bound. Otherwise the swap moves away from balance and the zero-size fee is the minimum.
                let fee = if pool.xp[*i] < pool.xp[*j] && pool.offpeg1e10 > W67_FEE_DENOMINATOR {
                    C::from_u64(pool.fee1e10)
                } else {
                    curve_dynamic_fee(&pool.xp[*i], &pool.xp[*j], pool.fee1e10, pool.offpeg1e10)?
                };
                let fee = w(&fee)?;
                let fd = P::from_u64(W67_FEE_DENOMINATOR);
                let keep = fd.sub(&fee).unwrap_or(P::ZERO);
                let (ri, rj) = match &pool.rates {
                    Some(r) => (w(&r[*i])?, w(&r[*j])?),
                    None => (P::from_u64(1), P::from_u64(1)),
                };
                let num = xj
                    .mul(&g.mul(&xi).ok_or_else(o)?.add(&h).ok_or_else(o)?)
                    .ok_or_else(o)?
                    .mul(&keep)
                    .ok_or_else(o)?
                    .mul(&ri)
                    .ok_or_else(o)?;
                let den = xi
                    .mul(&g.mul(&xj).ok_or_else(o)?.add(&h).ok_or_else(o)?)
                    .ok_or_else(o)?
                    .mul(&fd)
                    .ok_or_else(o)?
                    .mul(&rj)
                    .ok_or_else(o)?;
                Ok((num, den))
            }
        }
    }
}

/// The sqrt price where the first unit of input actually trades, walking exactly like `evm_v3_v4_run`: ticks sitting at
/// the current price are crossed first, zero-liquidity stretches jump free to the next listed tick (crossing it).
/// `None` when the pool is boundary-locked, reaches its limit, runs out of listed ticks with no liquidity, or a crossing
/// drives liquidity out of range (every such quote refuses, so the hop is dead at the margin).
fn v4_first_active_sqrt(pool: &EvmV3V4Pool, locked: bool) -> Option<u128> {
    if locked {
        return None;
    }
    let limit = pool.sqrt_price_limit_x96;
    let (mut s, mut liq, mut i) = (pool.sqrt_price_x96, pool.liquidity, 0usize);
    loop {
        if s == limit {
            return None;
        }
        let tick = pool.ticks.get(i).filter(|t| {
            if pool.zero_for_one {
                t.sqrt_price_x96 >= limit
            } else {
                t.sqrt_price_x96 <= limit
            }
        });
        let target = tick.map_or(limit, |t| t.sqrt_price_x96);
        if target != s && liq > 0 {
            return Some(s);
        }
        let t = tick?;
        s = target;
        let net = t.liquidity_net;
        liq = if (net >= 0) != pool.zero_for_one {
            liq.checked_add(net.unsigned_abs())?
        } else {
            liq.checked_sub(net.unsigned_abs())?
        };
        i += 1;
    }
}

fn parse_v4(o: &Map<String, Value>) -> R<Venue> {
    let in_range = |v: u128| (MC_MIN_SQRT_PRICE_X96..=MC_MAX_SQRT_PRICE_X96).contains(&v);
    let s0 = as_u128(req(o, "sqrtPriceX96")?, "sqrtPriceX96")?;
    if !in_range(s0) {
        return refuse("sqrtPriceX96 out of range");
    }
    let liquidity = as_u128(req(o, "liquidity")?, "liquidity")?;
    let zero_for_one = as_bool(req(o, "zeroForOne")?, "zeroForOne")?;
    let fee_ppm = as_u128(req(o, "feePpm")?, "feePpm")?;
    let hook_fee_ppm = opt_u128(o, "hookFeePpm", 0)?;
    if fee_ppm >= W67_PPM || hook_fee_ppm >= W67_PPM || fee_ppm + hook_fee_ppm >= W67_PPM {
        return refuse("total fee (feePpm + hookFeePpm) must be below 1,000,000");
    }
    let empty: Vec<Value> = Vec::new();
    let ticks_v: &Vec<Value> = match field(o, "ticks") {
        Some(v) => as_arr(v, "ticks", 0, MC_MAX_TICKS)?,
        None => &empty,
    };
    let mut ticks = Vec::with_capacity(ticks_v.len());
    for (k, t) in ticks_v.iter().enumerate() {
        let to = obj(t, &format!("ticks[{k}]"))?;
        let sp = as_u128(req(to, "sqrtPriceX96")?, "tick sqrtPriceX96")?;
        if !in_range(sp) {
            return refuse(format!("ticks[{k}].sqrtPriceX96 out of range"));
        }
        let net = as_i128(req(to, "liquidityNet")?, "tick liquidityNet")?;
        ticks.push(EvmTick { sqrt_price_x96: sp, liquidity_net: net });
    }
    let limit = match field(o, "sqrtPriceLimitX96") {
        Some(v) => {
            let l = as_u128(v, "sqrtPriceLimitX96")?;
            if !in_range(l) {
                return refuse("sqrtPriceLimitX96 out of range");
            }
            l
        }
        None if zero_for_one => MC_MIN_SQRT_PRICE_X96 + 1,
        None => MC_MAX_SQRT_PRICE_X96,
    };
    let locked = if zero_for_one { limit >= s0 } else { limit <= s0 };
    let mut prev = s0;
    for (k, t) in ticks.iter().enumerate() {
        let v = t.sqrt_price_x96;
        let ordered = if zero_for_one { if k == 0 { v <= prev } else { v < prev } } else { v > prev };
        if !ordered {
            return refuse("ticks must run strictly in the swap direction from sqrtPriceX96");
        }
        prev = v;
    }
    Ok(Venue::V4 {
        pool: EvmV3V4Pool {
            sqrt_price_x96: s0,
            liquidity,
            ticks,
            zero_for_one,
            fee_ppm: fee_ppm as u32,
            hook_fee_ppm: hook_fee_ppm as u32,
            sqrt_price_limit_x96: limit,
        },
        locked,
    })
}

/// Parses one venue `{ kind: "v2" | "v4" | "curve", ... }`.
pub fn parse_venue(v: &Value, what: &str) -> R<Venue> {
    let o = obj(v, what)?;
    let kind = req(o, "kind")?.as_str().ok_or_else(|| format!("{what}.kind must be a string"))?;
    match kind {
        "v2" => {
            let reserve_in = as_u128(req(o, "reserveIn")?, "reserveIn")?;
            let reserve_out = as_u128(req(o, "reserveOut")?, "reserveOut")?;
            if reserve_in == 0 || reserve_out == 0 {
                return refuse(format!("{what}: V2 reserves must be positive"));
            }
            let fee = opt_u128(o, "feePpm", 3_000)?;
            if fee >= W67_PPM {
                return refuse(format!("{what}: feePpm must be below 1,000,000"));
            }
            Ok(Venue::V2 { reserve_in, reserve_out, fee_ppm: fee as u32 })
        }
        "v3" | "v4" => parse_v4(o).map_err(|e| format!("{what}: {e}")),
        "curve" => {
            let pool = parse_curve_pool(o).map_err(|e| format!("{what}: {e}"))?;
            let i = parse_index(o, "i")?;
            let j = parse_index(o, "j")?;
            pool.check(i, j).map_err(|e| format!("{what}: {e}"))?;
            let d = curve_get_d(&pool.xp, pool.amp);
            Ok(Venue::Curve { pool, i, j, d })
        }
        _ => refuse(format!("{what}.kind must be v2, v3, v4 or curve")),
    }
}

// ------------------------------------------------------------------------------------------------ 2. split-swap water-fill
/// Exact output totals can exceed u128 (16 venues), so sums are 256-bit.
type Tot = W;

struct Evals<'a> {
    venues: &'a [Venue],
    cache: Vec<HashMap<u128, Option<u128>>>,
}

impl Evals<'_> {
    fn ev(&mut self, k: usize, x: u128) -> Option<u128> {
        if x == 0 {
            return Some(0);
        }
        if let Some(v) = self.cache[k].get(&x) {
            return *v;
        }
        let v = self.venues[k].quote(x);
        self.cache[k].insert(x, v);
        v
    }

    /// `findVenueCapacity` with no cap state: (capacity, output at the full amount if it fills).
    fn capacity(&mut self, k: usize, max_input: u128) -> (u128, Option<u128>) {
        if max_input == 0 {
            return (0, Some(0));
        }
        match self.ev(k, max_input) {
            Some(0) => (0, None),
            Some(out) => (max_input, Some(out)),
            None => {
                if self.ev(k, 1).is_none() {
                    return (0, None);
                }
                let (mut lo, mut hi) = (1u128, max_input);
                while lo + 1 < hi {
                    let mid = lo + (hi - lo) / 2;
                    if self.ev(k, mid).is_none() {
                        hi = mid;
                    } else {
                        lo = mid;
                    }
                }
                match self.ev(k, lo) {
                    None | Some(0) => (0, None),
                    Some(_) => (lo, None),
                }
            }
        }
    }
}

#[derive(Clone, Copy)]
struct PairRes {
    xa: u128,
    xb: u128,
    oa: u128,
    ob: u128,
    tot: Tot,
}

fn tot2(a: u128, b: u128) -> Tot {
    W::from_u128(a).add(&W::from_u128(b)).unwrap_or(W::ZERO)
}

fn golden_step(width: u128) -> u128 {
    let d = mul_div_floor(width, W67_GOLDEN_NUM, W67_GOLDEN_DEN).unwrap_or(0);
    let half = (width >> 1) + 1;
    d.max(half)
}

/// Total of an optional pair result, `None` sorting below every real total (the JS `?? -1n`).
fn tv(r: &Option<PairRes>) -> Option<Tot> {
    r.map(|p| p.tot)
}

#[allow(clippy::too_many_arguments)]
fn optimize_two(
    ev: &mut Evals,
    total: u128,
    a: usize,
    b: usize,
    cap_a: u128,
    cap_b: u128,
    grid_points: u32,
    max_steps: u32,
) -> Option<PairRes> {
    let lo = total.saturating_sub(cap_b);
    let hi = cap_a.min(total);
    if lo > hi {
        return None;
    }
    let pair = |x: u128, ev: &mut Evals| -> Option<PairRes> {
        let xb = total - x;
        let oa = ev.ev(a, x)?;
        let ob = ev.ev(b, xb)?;
        Some(PairRes { xa: x, xb, oa, ob, tot: tot2(oa, ob) })
    };
    let mut best: Option<PairRes> = None;
    let consider = |best: &mut Option<PairRes>, r: Option<PairRes>| {
        if let Some(r) = r {
            if best.map_or(true, |b| r.tot > b.tot) {
                *best = Some(r);
            }
        }
    };
    let r = pair(lo, ev);
    consider(&mut best, r);
    let r = pair(hi, ev);
    consider(&mut best, r);
    if hi - lo <= 8 {
        // JS `for (x = lo + 1n; x < hi; x++)`; never forms lo + 1 when lo == hi (lo may be u128::MAX).
        if lo < hi {
            for x in (lo + 1)..hi {
                let r = pair(x, ev);
                consider(&mut best, r);
            }
        }
        return best;
    }
    let gp = if grid_points == 0 { 16 } else { grid_points };
    let steps = gp.clamp(4, 64) as u128;
    let mut samples: Vec<(u128, Option<PairRes>)> = Vec::with_capacity(steps as usize + 1);
    for i in 0..=steps {
        let x = if i == steps { hi } else { lo + mul_div_floor(hi - lo, i, steps).unwrap_or(0) };
        if samples.last().is_some_and(|s| s.0 == x) {
            continue;
        }
        let r = pair(x, ev);
        consider(&mut best, r);
        samples.push((x, r));
    }
    let mut peaks: Vec<(usize, Tot)> = Vec::new();
    for i in 0..samples.len() {
        let Some(cur) = tv(&samples[i].1) else { continue };
        let left = if i > 0 { tv(&samples[i - 1].1) } else { None };
        let right = if i + 1 < samples.len() { tv(&samples[i + 1].1) } else { None };
        if left.map_or(true, |l| cur >= l) && right.map_or(true, |r| cur >= r) {
            peaks.push((i, cur));
        }
    }
    peaks.sort_by(|p, q| q.1.cmp(&p.1).then(p.0.cmp(&q.0)));
    let take = if peaks.len() >= 2 && {
        let lhs = peaks[1].1.mul_u64(20);
        let rhs = peaks[0].1.mul_u64(19);
        matches!((lhs, rhs), (Some(l), Some(r)) if l >= r)
    } {
        2
    } else {
        1.min(peaks.len())
    };
    for &(pi, _) in peaks.iter().take(take) {
        let mut a_ = samples[pi.saturating_sub(1)].0;
        let mut b_ = samples[(pi + 1).min(samples.len() - 1)].0;
        if b_ - a_ <= 8 {
            for x in a_..=b_ {
                let r = pair(x, ev);
                consider(&mut best, r);
            }
            continue;
        }
        let step0 = golden_step(b_ - a_);
        let mut c = b_ - step0;
        let mut e = a_ + step0;
        if c <= a_ {
            c = a_ + 1;
        }
        if e >= b_ {
            e = b_ - 1;
        }
        if c >= e {
            c = a_ + (b_ - a_) / 3;
            e = b_ - (b_ - a_) / 3;
        }
        let mut fc = pair(c, ev);
        let mut fe = pair(e, ev);
        consider(&mut best, fc);
        consider(&mut best, fe);
        let mut iter = 0u32;
        while iter < max_steps && b_ - a_ > 8 {
            iter += 1;
            let left_wins = match (tv(&fc), tv(&fe)) {
                (_, None) => true,
                (None, Some(_)) => false,
                (Some(x), Some(y)) => x >= y,
            };
            if left_wins {
                b_ = e;
                e = c;
                fe = fc;
                let w = b_ - a_;
                if w <= 8 {
                    break;
                }
                let st = golden_step(w);
                c = b_ - st;
                if c <= a_ || c >= e {
                    // JS (a + e) >> 1; when e <= a it lands at or below a and the next line breaks.
                    c = if e > a_ { a_ + (e - a_) / 2 } else { a_ };
                }
                if c <= a_ || c >= e {
                    break;
                }
                fc = pair(c, ev);
                consider(&mut best, fc);
            } else {
                a_ = c;
                c = e;
                fc = fe;
                let w = b_ - a_;
                if w <= 8 {
                    break;
                }
                let st = golden_step(w);
                e = a_ + st;
                if e >= b_ || e <= c {
                    e = if b_ > c { c + (b_ - c) / 2 } else { c };
                }
                if e >= b_ || e <= c {
                    break;
                }
                fe = pair(e, ev);
                consider(&mut best, fe);
            }
        }
        if b_ - a_ <= 8 {
            for x in a_..=b_ {
                let r = pair(x, ev);
                consider(&mut best, r);
            }
        }
    }
    best
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplitQuote {
    pub total_out: Tot,
    pub allocations: Vec<u128>,
    pub outputs: Vec<u128>,
    pub single_best_out: Option<u128>,
    /// `-1` when no single venue fills the whole amount.
    pub single_best_index: i64,
}

/// `(sign, |value|)` product compare helper: is `g1 * d1 > g2 * d2` for signed gains `g` and unsigned deltas `d`?
fn gain_ratio_gt(g1: (bool, u128), d1: u128, g2: (bool, u128), d2: u128) -> bool {
    let p1 = W::from_u128(g1.1).mul(&W::from_u128(d1)).unwrap_or(W::ZERO);
    let p2 = W::from_u128(g2.1).mul(&W::from_u128(d2)).unwrap_or(W::ZERO);
    let n1 = g1.0 && !p1.is_zero();
    let n2 = g2.0 && !p2.is_zero();
    match (n1, n2) {
        (false, true) => true,
        (true, false) => false,
        (false, false) => p1 > p2,
        (true, true) => p1 < p2,
    }
}

/// Exact `quoteSplitExit(amount, venues, { gridPoints, maxSteps })`. `Ok(None)` is the JS `null` (cannot fill).
pub fn split_swap_waterfill(total: u128, venues: &[Venue], grid_points: u32, max_steps: u32) -> R<Option<SplitQuote>> {
    let k = venues.len();
    if k == 0 || k > W67_MAX_SPLIT_VENUES {
        return refuse(format!("pools must hold 1..={W67_MAX_SPLIT_VENUES} venues"));
    }
    if total == 0 {
        return Ok(Some(SplitQuote {
            total_out: Tot::ZERO,
            allocations: vec![0; k],
            outputs: vec![0; k],
            single_best_out: Some(0),
            single_best_index: 0,
        }));
    }
    let mut ev = Evals { venues, cache: (0..k).map(|_| HashMap::new()).collect() };
    let mut caps = vec![0u128; k];
    let mut cap_sum = 0u128;
    let mut single: Option<(u128, usize)> = None;
    for (i, cap_slot) in caps.iter_mut().enumerate() {
        let (cap, at_max) = ev.capacity(i, total);
        *cap_slot = cap;
        cap_sum = cap_sum.saturating_add(cap);
        if let Some(o) = at_max {
            if single.map_or(true, |(b, _)| o > b) {
                single = Some((o, i));
            }
        }
    }
    if cap_sum < total {
        return Ok(None);
    }
    if k == 1 {
        let o = single.map_or(0, |s| s.0);
        return Ok(Some(SplitQuote {
            total_out: W::from_u128(o),
            allocations: vec![total],
            outputs: vec![o],
            single_best_out: single.map(|s| s.0),
            single_best_index: 0,
        }));
    }
    let (mut alloc, mut outs, mut total_out);
    if k == 2 {
        let Some(r) = optimize_two(&mut ev, total, 0, 1, caps[0], caps[1], grid_points, max_steps) else {
            return Ok(None);
        };
        alloc = vec![r.xa, r.xb];
        outs = vec![r.oa, r.ob];
        total_out = r.tot;
    } else {
        alloc = vec![0u128; k];
        outs = vec![0u128; k];
        let mut rem = total;
        let step = |chunk: u128, alloc: &mut Vec<u128>, outs: &mut Vec<u128>, rem: &mut u128, ev: &mut Evals| -> bool {
            let mut best: Option<(usize, u128, (bool, u128), u128)> = None;
            for i in 0..k {
                if caps[i] <= alloc[i] {
                    continue;
                }
                let room = caps[i] - alloc[i];
                let delta = chunk.min(room).min(*rem);
                let Some(next) = ev.ev(i, alloc[i] + delta) else { continue };
                let gain = if next >= outs[i] { (false, next - outs[i]) } else { (true, outs[i] - next) };
                let take = match best {
                    None => true,
                    Some((_, bd, bg, _)) => gain_ratio_gt(gain, bd, bg, delta),
                };
                if take {
                    best = Some((i, delta, gain, next));
                }
            }
            match best {
                None => false,
                Some((i, d, _, next)) => {
                    alloc[i] += d;
                    outs[i] = next;
                    *rem -= d;
                    true
                }
            }
        };
        let coarse = (total / 32).max(1);
        let mut s = 0;
        while s < 64 && rem > 0 {
            s += 1;
            let chunk = if rem >= coarse { coarse } else { (rem / 8).max(1) };
            if !step(chunk, &mut alloc, &mut outs, &mut rem, &mut ev) {
                return Ok(None);
            }
        }
        let mut t = 0;
        while t < k + 4 && rem > 0 {
            t += 1;
            let r = rem;
            if !step(r, &mut alloc, &mut outs, &mut rem, &mut ev) {
                return Ok(None);
            }
        }
        if rem > 0 {
            return Ok(None);
        }
        for _pass in 0..2 {
            let mut improved = false;
            for i in 0..k {
                for j in (i + 1)..k {
                    let pair_total = alloc[i] + alloc[j];
                    if pair_total == 0 {
                        continue;
                    }
                    let res = optimize_two(
                        &mut ev,
                        pair_total,
                        i,
                        j,
                        caps[i],
                        caps[j],
                        grid_points.min(16),
                        max_steps.min(64),
                    );
                    if let Some(r) = res {
                        if r.tot > tot2(outs[i], outs[j]) {
                            alloc[i] = r.xa;
                            alloc[j] = r.xb;
                            outs[i] = r.oa;
                            outs[j] = r.ob;
                            improved = true;
                        }
                    }
                }
            }
            if !improved {
                break;
            }
        }
        total_out = Tot::ZERO;
        for o in &outs {
            total_out = total_out.add(&W::from_u128(*o)).ok_or(OVF)?;
        }
    }
    if let Some((so, si)) = single {
        if W::from_u128(so) >= total_out {
            alloc = vec![0; k];
            outs = vec![0; k];
            alloc[si] = total;
            outs[si] = so;
            total_out = W::from_u128(so);
        }
    }
    Ok(Some(SplitQuote {
        total_out,
        allocations: alloc,
        outputs: outs,
        single_best_out: single.map(|s| s.0),
        single_best_index: single.map_or(-1, |s| s.1 as i64),
    }))
}

fn opt_small(o: &Map<String, Value>, key: &str, default: u32, max: u32) -> R<u32> {
    match field(o, key) {
        None => Ok(default),
        Some(v) => {
            let x = as_u64(v, key)?;
            if x > max as u64 {
                return refuse(format!("{key} must be in [0, {max}]"));
            }
            Ok(x as u32)
        }
    }
}

/// Kernel 2 JSON entry: `{ amountIn, pools: [venue, ...], gridPoints?, maxSteps? }`.
pub fn split_swap_waterfill_quote_json(input: &str) -> R<String> {
    let root = parse_root(input)?;
    let o = obj(&root, "split input")?;
    let total = as_u128(req(o, "amountIn")?, "amountIn")?;
    let pools_v = as_arr(req(o, "pools")?, "pools", 1, W67_MAX_SPLIT_VENUES)?;
    let venues = pools_v
        .iter()
        .enumerate()
        .map(|(k, v)| parse_venue(v, &format!("pools[{k}]")))
        .collect::<R<Vec<_>>>()?;
    let grid = opt_small(o, "gridPoints", W67_DEFAULT_GRID_POINTS, 1_024)?;
    let steps = opt_small(o, "maxSteps", W67_DEFAULT_MAX_STEPS, 1_024)?;
    let res = split_swap_waterfill(total, &venues, grid, steps)?;
    Ok(match res {
        None => json!({ "feasible": false }),
        Some(q) => json!({
            "feasible": true,
            "totalOut": q.total_out.to_dec(),
            "allocations": q.allocations.iter().map(|v| v.to_string()).collect::<Vec<_>>(),
            "outputs": q.outputs.iter().map(|v| v.to_string()).collect::<Vec<_>>(),
            "singleBestOut": q.single_best_out.map(|v| v.to_string()),
            "singleBestIndex": q.single_best_index.to_string(),
        }),
    }
    .to_string())
}

// ------------------------------------------------------------------------------------------------ 3. multi-hop cycles
/// A flash lender profile (`sizeFlashloan` source).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Lender {
    pub kind: usize,
    pub fee_bps: u128,
    pub capacity: u128,
    pub provider: String,
    pub index: usize,
}

#[derive(Debug, Clone)]
pub struct Cycle {
    pub hops: Vec<Venue>,
    pub max_borrow: u128,
    pub lot_size: Option<u128>,
    pub wei_numerator: u128,
    pub wei_denominator: u128,
    pub gas_units: Option<u128>,
    pub lenders: Option<Vec<Lender>>,
    /// The first repeated non-empty canonical hop pool id (`poolId`, else `address`; trimmed, lowercased), if any.
    pub duplicate_pool: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GasCfg {
    pub gas_units: u128,
    pub base_fee_per_gas_wei: u128,
    pub l1_data_fee_wei: u128,
    pub max_priority_cap_wei: u128,
    pub max_tx_cost_wei: u128,
    pub rolling_budget_wei: u128,
    pub bid_share_bps: u128,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Sized {
    pub lender_index: usize,
    pub lender_kind: &'static str,
    pub borrow_amount: u128,
    pub expected_out: u128,
    pub lot_size: u128,
    pub flash_fee: u128,
    pub gross_profit_wei: i128,
    pub gas_cost_wei: u128,
    pub net_profit_wei: i128,
    pub priority_bid_wei: u128,
    pub priority_fee_per_gas_wei: u128,
    /// Certified gap: the largest bound of any unsearched gap minus the winner's raw profit (0 when exact).
    pub optimality_gap_raw: u128,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CycleOutcome {
    /// The exact marginal product of the cycle is not above 1.
    PrefilterReject,
    /// `sizeFlashloan` returned `null` (no positive net at any lattice point, or gas above the cost cap).
    NoProfit,
    Sized(Sized),
    /// The cycle could not be priced (overflow, unpriceable hop); skipped fail-closed.
    Refused(String),
}

/// Exact rational marginal product of the cycle: `(prod num, prod den)`; profitable at the margin iff `num > den`.
pub fn cycle_marginal_rational(hops: &[Venue]) -> R<(P, P)> {
    let (mut num, mut den) = (P::from_u64(1), P::from_u64(1));
    let o = || "overflow: cycle rational exceeds 6144 bits".to_string();
    for h in hops {
        let (a, b) = h.marginal_rate()?;
        num = num.mul(&a).ok_or_else(o)?;
        den = den.mul(&b).ok_or_else(o)?;
    }
    Ok((num, den))
}

fn chain_quote(hops: &[Venue], amount: u128) -> Option<u128> {
    let mut a = amount;
    for h in hops {
        a = h.quote(a)?;
    }
    Some(a)
}

fn repay_fee(amount: u128, fee_bps: u128, aave: bool) -> Option<u128> {
    if aave {
        let p = W::from_u128(amount).mul(&W::from_u128(fee_bps))?.add(&W::from_u128(W67_BPS / 2))?;
        p.div(&W::from_u128(W67_BPS))?.to_u128()
    } else {
        mul_div_ceil(amount, fee_bps, W67_BPS)
    }
}

fn to_wei(profit: i128, num: u128, den: u128) -> Option<i128> {
    if profit >= 0 {
        i128::try_from(mul_div_floor(profit as u128, num, den)?).ok()
    } else {
        let v = mul_div_ceil(profit.unsigned_abs(), num, den)?;
        if v > i128::MAX as u128 {
            return None;
        }
        Some(-(v as i128))
    }
}

/// A signed bound `quote(r) - repayment(l)` in (-2^128, 2^128): sign and magnitude (zero is never negative).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Bound {
    neg: bool,
    mag: u128,
}

impl Bound {
    fn diff(a: u128, b: u128) -> Self {
        if a >= b {
            Bound { neg: false, mag: a - b }
        } else {
            Bound { neg: true, mag: b - a }
        }
    }
    fn of(v: i128) -> Self {
        Bound { neg: v < 0, mag: v.unsigned_abs() }
    }
}

impl Ord for Bound {
    fn cmp(&self, o: &Self) -> Ordering {
        match (self.neg, o.neg) {
            (false, false) => self.mag.cmp(&o.mag),
            (true, true) => o.mag.cmp(&self.mag),
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
        }
    }
}

impl PartialOrd for Bound {
    fn partial_cmp(&self, o: &Self) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}

/// A lattice gap `[l, r]` with `quote(amount_at(r)) <= q`. Max-heap order (the JS `makeGapQueue`): relative bound
/// `bound^2 / amount_at(l)` desc by exact cross-multiplication `sq * o.amt_l` vs `o.sq * amt_l`, then `l` asc. Every
/// queued bound is positive (`open` requires `bound >= min_win >= 1`), `bound.mag < 2^128` and `amt_l < 2^128`, so each
/// product is below 2^384 and fits `W` exactly. Gaps are disjoint, so `l` is unique and the pop sequence matches JS.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Gap {
    bound: Bound,
    l: u128,
    r: u128,
    q: u128,
    amt_l: u128,
    /// `bound.mag^2` (< 2^256).
    sq: W,
}

impl Gap {
    fn key(&self, o: &Self) -> W {
        // sq < 2^256 and amt_l < 2^128: the product is < 2^384, inside W's six limbs.
        self.sq.mul(&W::from_u128(o.amt_l)).expect("bound^2 * amount < 2^384")
    }
}

impl Ord for Gap {
    fn cmp(&self, o: &Self) -> Ordering {
        self.key(o).cmp(&o.key(self)).then(o.l.cmp(&self.l)).then(self.r.cmp(&o.r)).then(self.q.cmp(&o.q))
    }
}

impl PartialOrd for Gap {
    fn partial_cmp(&self, o: &Self) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}

/// Memoized quote shared by every lender of one cycle (the JS `receive`); `size_cycle` quotes the hop chain.
struct QuoteCache<F: FnMut(u128) -> Option<u128>> {
    quote: F,
    cache: HashMap<u128, Option<u128>>,
}

impl<F: FnMut(u128) -> Option<u128>> QuoteCache<F> {
    fn new(quote: F) -> Self {
        QuoteCache { quote, cache: HashMap::new() }
    }
    fn receive(&mut self, amount: u128) -> Option<u128> {
        if let Some(v) = self.cache.get(&amount) {
            return *v;
        }
        let v = (self.quote)(amount);
        self.cache.insert(amount, v);
        v
    }
}

/// `sizeFlashloan`'s `epsOf(t)`: `max(ceil(den / num), t * W67_EPS_BPS / 10,000)`; `None` is the JS `NO_QUOTE`.
fn eps_of(t: Option<i128>, min_unit: u128) -> u128 {
    let rel = match t {
        Some(v) if v > 0 => mul_div_floor(v as u128, W67_EPS_BPS, W67_BPS).unwrap_or(u128::MAX),
        _ => 0,
    };
    rel.max(min_unit)
}

/// `a - b >= eps` for raw profits (`None` = `NO_QUOTE`, below every profit by more than any u128).
fn gain_at_least(a: Option<i128>, b: Option<i128>, eps: u128) -> bool {
    match (a, b) {
        (_, None) => a.is_some(),
        (None, Some(_)) => false,
        (Some(x), Some(y)) => x >= y && x.abs_diff(y) >= eps,
    }
}

/// `profit >= minWinProfit` (`min_win` `None`: above u128, nothing reaches it).
fn reaches(p: Option<i128>, min_win: Option<u128>) -> bool {
    match (p, min_win) {
        (Some(v), Some(m)) => v >= 0 && v as u128 >= m,
        _ => false,
    }
}

/// One lender's `sizeFlashloan` search state: the lattice, the incumbent, every probed index and the gap queue.
struct LatticeSearch<'q, F: FnMut(u128) -> Option<u128>> {
    quotes: &'q mut QuoteCache<F>,
    step: u128,
    cap: u128,
    fee_bps: u128,
    aave: bool,
    best_index: u128,
    best_amount: u128,
    /// Raw repayment-token profit; `None` is the JS `NO_QUOTE` (below every real profit, as `Option`'s order is).
    best_profit: Option<i128>,
    probed: Vec<u128>,
    /// Smallest raw profit that nets > 0 wei after gas; `None` when it exceeds u128 (nothing can win).
    min_win: Option<u128>,
    /// Smallest raw profit step that moves the rounded wei value by >= 1 wei: `ceil(den / num)`.
    min_unit: u128,
    /// The winning raw profit of the lenders searched before this one (`None`: no winner yet).
    winner_profit: Option<i128>,
    /// Largest bound of a pruned gap (`None` = `NO_QUOTE`).
    dropped: Option<Bound>,
    /// Lattice points inside queued gaps.
    open_width: u128,
    queue: BinaryHeap<Gap>,
}

impl<'q, F: FnMut(u128) -> Option<u128>> LatticeSearch<'q, F> {
    #[allow(clippy::too_many_arguments)]
    fn new(
        quotes: &'q mut QuoteCache<F>,
        step: u128,
        cap: u128,
        fee_bps: u128,
        aave: bool,
        min_win: Option<u128>,
        min_unit: u128,
        winner_profit: Option<i128>,
    ) -> Self {
        LatticeSearch {
            quotes,
            step,
            cap,
            fee_bps,
            aave,
            best_index: 0,
            best_amount: 0,
            best_profit: None,
            probed: Vec::new(),
            min_win,
            min_unit,
            winner_profit,
            dropped: None,
            open_width: 0,
            queue: BinaryHeap::new(),
        }
    }

    fn amount_at(&self, i: u128) -> u128 {
        i.checked_mul(self.step).map_or(self.cap, |v| v.min(self.cap))
    }

    fn repayment(&self, amount: u128) -> R<u128> {
        let ovf = || "overflow: sizer value exceeds i128".to_string();
        let fee = repay_fee(amount, self.fee_bps, self.aave).ok_or_else(ovf)?;
        amount.checked_add(fee).ok_or_else(ovf)
    }

    fn incumbent(&self) -> Option<i128> {
        self.best_profit.max(self.winner_profit)
    }

    fn probe(&mut self, i: u128) -> R<Option<i128>> {
        let ovf = || "overflow: sizer value exceeds i128".to_string();
        let amount = self.amount_at(i);
        let out = self.quotes.receive(amount);
        self.probed.push(i);
        let Some(out) = out else { return Ok(None) };
        let rep = self.repayment(amount)?;
        let profit = if out >= rep {
            i128::try_from(out - rep).map_err(|_| ovf())?
        } else {
            -i128::try_from(rep - out).map_err(|_| ovf())?
        };
        if self.best_profit.map_or(true, |bp| profit > bp || (profit == bp && amount < self.best_amount)) {
            self.best_index = i;
            self.best_amount = amount;
            self.best_profit = Some(profit);
        }
        Ok(Some(profit))
    }

    /// `sizeFlashloan`'s `refine(a, b)`: golden-section on lattice indices `[a, b]` until at most `W67_SCAN_WIDTH`
    /// points remain, then every remaining index is probed exactly. `None` (no quote) sorts below every profit.
    fn refine(&mut self, mut a: u128, mut b: u128) -> R<()> {
        if b - a > W67_SCAN_WIDTH {
            let mut c = b - golden_step(b - a);
            let mut e = a + golden_step(b - a);
            let mut fc = self.probe(c)?;
            let mut fe = self.probe(e)?;
            while b - a > W67_SCAN_WIDTH {
                if fc >= fe {
                    b = e;
                    e = c;
                    fe = fc;
                    c = b - golden_step(b - a);
                    if c <= a || c >= e {
                        c = (a + e) >> 1;
                    }
                    fc = self.probe(c)?;
                } else {
                    a = c;
                    c = e;
                    fc = fe;
                    e = a + golden_step(b - a);
                    if e <= c || e >= b {
                        e = (c + b) >> 1;
                    }
                    fe = self.probe(e)?;
                }
            }
        }
        let mut i = a;
        while i <= b {
            self.probe(i)?;
            i += 1;
        }
        Ok(())
    }

    /// Golden-section between the best point's nearest probed neighbours (the JS `refineAroundBest`).
    fn refine_around_best(&mut self) -> R<()> {
        let best = self.best_index;
        let (mut lo, mut hi) = (best, best);
        for &i in &self.probed {
            if i < best && (lo == best || i > lo) {
                lo = i;
            }
            if i > best && (hi == best || i < hi) {
                hi = i;
            }
        }
        self.refine(lo, hi)
    }

    /// The JS `open(l, bound)`: the gap can beat the incumbent `t` by `eps` (or, with `eps = 1`, tie this lender's
    /// best at a smaller amount while beating the winner).
    fn open(&self, l: u128, bound: Bound) -> bool {
        let Some(min_win) = self.min_win else { return false };
        if bound.neg || bound.mag < min_win {
            return false;
        }
        let t = self.incumbent();
        let eps = eps_of(t, self.min_unit);
        let Some(t) = t else { return true };
        let beats = if t < 0 {
            let below = t.unsigned_abs();
            below >= eps || bound.mag >= eps - below
        } else {
            (t as u128).checked_add(eps).is_some_and(|need| bound.mag >= need)
        };
        beats
            || (eps == 1
                && t >= 0
                && bound.mag == t as u128
                && self.best_profit == Some(t)
                && Some(t) > self.winner_profit
                && self.amount_at(l) < self.best_amount)
    }

    fn push_gap(&mut self, l: u128, r: u128, q: u128) -> R<()> {
        if l > r {
            return Ok(());
        }
        let amt_l = self.amount_at(l);
        let bound = Bound::diff(q, self.repayment(amt_l)?);
        if self.open(l, bound) {
            let mag = W::from_u128(bound.mag);
            let sq = mag.mul(&mag).ok_or("overflow: sizer bound^2 exceeds 384 bits")?;
            self.queue.push(Gap { bound, l, r, q, amt_l, sq });
            self.open_width += r - l + 1;
        } else if self.dropped.map_or(true, |d| bound > d) {
            self.dropped = Some(bound);
        }
        Ok(())
    }

    /// The JS `sizeFlashloan` search for one lender, step for step: geometric seeds 1, 2, 4, ..., last, every amount
    /// already quoted on this lattice, a golden-section refine around the best point, then the eps-optimal best-first
    /// branch-and-bound over the gaps between all probed points (budget, stall and refine-on-gain rules included).
    fn run(&mut self, last: u128) -> R<()> {
        let mut i = 1u128;
        while i < last {
            self.probe(i)?;
            i <<= 1;
        }
        self.probe(last)?;
        // Amounts already quoted (capacity search, earlier lenders) are free probes on this lattice; the set, not
        // the order, decides the incumbent and the gaps, so HashMap order is fine.
        let known: Vec<u128> =
            self.quotes.cache.keys().copied().filter(|&a| a >= 1 && a < self.cap && a % self.step == 0).collect();
        for a in known {
            self.probe(a / self.step)?;
        }
        self.refine_around_best()?;
        let mut points = self.probed.clone();
        points.sort_unstable();
        points.dedup();
        // amount_at(last) == cap is quotable, so every gap gets the nearest quotable point to its right.
        let mut right_quote = self.quotes.cache.get(&self.cap).copied().flatten()
            .ok_or("internal: the capacity endpoint lost its quote")?;
        for k in (1..points.len()).rev() {
            if let Some(o) = self.quotes.cache.get(&self.amount_at(points[k])).copied().flatten() {
                right_quote = o;
            }
            self.push_gap(points[k - 1] + 1, points[k] - 1, right_quote)?;
        }
        let start = self.probed.len();
        let mut splits = 0u32;
        let mut last_gain = 0u32;
        while let Some(gap) = self.queue.pop() {
            let width = gap.r - gap.l + 1;
            self.open_width -= width;
            // Relative order, not raw bound: a gap the incumbent has overtaken is dropped (its bound still counts
            // toward the certified upper bound) and costs no split.
            if !self.open(gap.l, gap.bound) {
                if self.dropped.map_or(true, |d| gap.bound > d) {
                    self.dropped = Some(gap.bound);
                }
                continue;
            }
            let work = self.probed.len() - start;
            if work >= W67_SEARCH_BUDGET as usize
                || (splits - last_gain >= W67_STALL_SPLITS
                    && self.open_width + width > (W67_SEARCH_BUDGET as usize - work) as u128)
            {
                self.queue.push(gap);
                self.open_width += width;
                break;
            }
            splits += 1;
            let before = self.incumbent();
            let prev_best = self.best_profit;
            let mark = self.probed.len();
            let mid = gap.l + (gap.r - gap.l) / 2;
            self.probe(mid)?;
            // A new winning region: golden-section to its local peak before the queue order resumes.
            if self.best_profit > before
                && reaches(self.best_profit, self.min_win)
                && gain_at_least(self.best_profit, prev_best, eps_of(prev_best, self.min_unit))
            {
                self.refine_around_best()?;
            }
            let after = self.incumbent();
            if !reaches(after, self.min_win) || gain_at_least(after, before, eps_of(before, self.min_unit)) {
                last_gain = splits;
            }
            // Re-split the gap at every point probed in this split (the midpoint and any refine probes, all inside
            // it): queued gaps never hold a probed point, so open_width counts unprobed points only.
            let mut inside: Vec<u128> =
                self.probed[mark..].iter().copied().filter(|&i| i >= gap.l && i <= gap.r).collect();
            inside.sort_unstable();
            inside.dedup();
            let (mut hi, mut rq) = (gap.r, gap.q);
            // p >= gap.l >= 1, so p - 1 cannot underflow; push_gap ignores an empty [l, r].
            for &p in inside.iter().rev() {
                self.push_gap(p + 1, hi, rq)?;
                if let Some(o) = self.quotes.cache.get(&self.amount_at(p)).copied().flatten() {
                    rq = o;
                }
                hi = p - 1;
            }
            self.push_gap(gap.l, hi, rq)?;
        }
        Ok(())
    }

    /// Certified upper bound on every lattice point's raw profit: max(best, largest pruned or still-queued bound).
    fn upper(&self) -> Option<Bound> {
        let head = self.queue.iter().map(|g| g.bound).max();
        self.best_profit.map(Bound::of).max(self.dropped).max(head)
    }
}

fn utf16_cmp(a: &str, b: &str) -> Ordering {
    a.encode_utf16().cmp(b.encode_utf16())
}

/// Exact `sizeFlashloan` for one cycle (its `quote` = the hop chain). `Ok(None)` is the JS `null`.
pub fn size_cycle(cycle: &Cycle, lenders: &[Lender], gas: &GasCfg) -> R<Option<Sized>> {
    let ovf = || "overflow: sizer value exceeds i128".to_string();
    let limit = cycle.max_borrow;
    if limit == 0 || limit >> W67_MAX_BORROW_BITS != 0 {
        return refuse(format!("maxBorrow must be in [1, 2^{W67_MAX_BORROW_BITS} - 1]"));
    }
    let units = cycle.gas_units.unwrap_or(gas.gas_units);
    if units == 0 || gas.base_fee_per_gas_wei == 0 {
        return refuse("gasUnits and baseFeePerGasWei must be positive");
    }
    let (num, den) = (cycle.wei_numerator, cycle.wei_denominator);
    if num == 0 || den == 0 {
        return refuse("weiNumerator and weiDenominator must be positive");
    }
    let cost_cap = gas.max_tx_cost_wei.min(gas.rolling_budget_wei);
    let gas_cost = match units.checked_mul(gas.base_fee_per_gas_wei).and_then(|g| g.checked_add(gas.l1_data_fee_wei)) {
        Some(g) => g,
        None => return Ok(None), // exceeds u128 >= costCap: the JS returns null
    };
    if gas_cost >= cost_cap {
        return Ok(None);
    }
    if gas_cost > (i128::MAX as u128) / 2 {
        return refuse("gas cost exceeds the native i128 profit range");
    }
    let gas_i = gas_cost as i128;
    let bid_cap = gas.max_priority_cap_wei.min(cost_cap - gas_cost);
    let mut sources: Vec<&Lender> = lenders.iter().collect();
    sources.sort_by(|a, b| a.fee_bps.cmp(&b.fee_bps).then(a.kind.cmp(&b.kind)).then(utf16_cmp(&a.provider, &b.provider)));

    let mut quotes = QuoteCache::new(|amount| chain_quote(&cycle.hops, amount));
    // Smallest raw profit whose rounded wei value clears gas: ceil((gas + 1) * den / num), in 384-bit.
    let min_win = W::from_u128(gas_cost)
        .add_u64(1)
        .and_then(|g| g.mul(&W::from_u128(den)))
        .and_then(|g| g.add(&W::from_u128(num - 1)))
        .and_then(|g| g.div(&W::from_u128(num)))
        .and_then(|g| g.to_u128());
    let min_unit = ceil_div(den, num).ok_or_else(ovf)?;
    // lot = lotSize, else one raw token unit (the lattice is then every integer amount up to `cap`).
    let step = cycle.lot_size.unwrap_or(1);
    let (mut known_good, mut known_bad) = (0u128, None::<u128>);
    let mut searched: Vec<(u128, u128, bool)> = Vec::new();
    let mut upper: Option<Bound> = None;
    let mut winner: Option<Sized> = None;
    let mut winner_profit: Option<i128> = None;
    for src in sources {
        let aave = LENDER_KINDS[src.kind].0 == "AAVE";
        let mut cap = src.capacity.min(limit);
        if cap == 0 {
            continue;
        }
        // A cap at or past an amount already quoted null skips its own quote: the frontier lies below.
        if known_bad.is_some_and(|b| cap >= b) || quotes.receive(cap).is_none() {
            let mut lo = if known_good < cap { known_good } else { 0 };
            let mut hi = match known_bad {
                Some(b) if b > lo && b < cap => b,
                _ => cap,
            };
            while lo + 1 < hi {
                let mid = lo + (hi - lo) / 2;
                if quotes.receive(mid).is_none() {
                    hi = mid;
                } else {
                    lo = mid;
                }
            }
            if known_bad.map_or(true, |b| hi < b) {
                known_bad = Some(hi);
            }
            cap = lo;
        }
        if cap == 0 {
            continue;
        }
        known_good = known_good.max(cap);
        let fee = src.fee_bps;
        // Dominated: an earlier lender repays no more at every amount (fee 0, or no larger fee with rounding no
        // coarser) over a lattice containing this one, so this one never nets strictly more.
        if searched.iter().any(|&(c, f, a)| {
            c >= cap && (step == 1 || c == cap || cap % step == 0) && f <= fee && (f == 0 || a || !aave)
        }) {
            continue;
        }
        searched.push((cap, fee, aave));
        let last = ceil_div(cap, step).ok_or_else(ovf)?;
        let mut search = LatticeSearch::new(&mut quotes, step, cap, fee, aave, min_win, min_unit, winner_profit);
        // Gas is one constant per source and `to_wei` is monotone, so raw profit orders lattice points as net wei does.
        search.run(last)?;
        upper = upper.max(search.upper());
        let (best_amount, best_profit) = (search.best_amount, search.best_profit);
        let repayment = |amount: u128| -> R<u128> {
            let fee = repay_fee(amount, src.fee_bps, aave).ok_or_else(ovf)?;
            amount.checked_add(fee).ok_or_else(ovf)
        };
        // A non-positive raw profit can never net positive (num, den, gas >= 1), so skip this
        // lender before to_wei: a huge loss must not overflow and refuse the whole cycle.
        let Some(p) = best_profit.filter(|&p| p > 0) else { continue; };
        let best_gross = to_wei(p, num, den).ok_or_else(ovf)?;
        let best_net = best_gross.checked_sub(gas_i).ok_or_else(ovf)?;
        if best_amount > 0 && best_net > 0 && winner.as_ref().map_or(true, |w| best_net > w.net_profit_wei) {
            let bid = bid_cap.min(mul_div_floor(best_net as u128, gas.bid_share_bps, W67_BPS).ok_or_else(ovf)?);
            let expected_out = quotes.receive(best_amount).ok_or("internal: winning borrow lost its quote")?;
            winner_profit = Some(p);
            winner = Some(Sized {
                lender_index: src.index,
                lender_kind: LENDER_KINDS[src.kind].0,
                borrow_amount: best_amount,
                expected_out,
                lot_size: step,
                flash_fee: repayment(best_amount)? - best_amount,
                gross_profit_wei: best_gross,
                gas_cost_wei: gas_cost,
                net_profit_wei: best_net,
                priority_bid_wei: bid,
                priority_fee_per_gas_wei: bid / units,
                optimality_gap_raw: 0,
            });
        }
    }
    if let (Some(w), Some(wp), Some(u)) = (winner.as_mut(), winner_profit, upper) {
        // upper >= winner raw profit > 0, so the bound is non-negative here.
        w.optimality_gap_raw = if u > Bound::of(wp) { u.mag - wp as u128 } else { 0 };
    }
    Ok(winner)
}

/// Evaluates every cycle (pre-filter, then size) and returns per-cycle outcomes plus the strictly best `(index, Sized)`.
pub fn multihop_cycle_eval_and_size(
    cycles: &[Cycle],
    lenders: &[Lender],
    gas: &GasCfg,
    prefilter: bool,
) -> (Vec<CycleOutcome>, Option<(usize, Sized)>) {
    let mut outcomes = Vec::with_capacity(cycles.len());
    let mut best: Option<(usize, Sized)> = None;
    for (ci, cyc) in cycles.iter().enumerate() {
        if let Some(id) = &cyc.duplicate_pool {
            outcomes.push(CycleOutcome::Refused(format!("pool {id} appears twice in one cycle (stale-reserve reuse)")));
            continue;
        }
        if prefilter {
            match cycle_marginal_rational(&cyc.hops) {
                Err(e) => {
                    outcomes.push(CycleOutcome::Refused(e));
                    continue;
                }
                Ok((n, d)) if n <= d => {
                    outcomes.push(CycleOutcome::PrefilterReject);
                    continue;
                }
                Ok(_) => {}
            }
        }
        let ls = cyc.lenders.as_deref().unwrap_or(lenders);
        match size_cycle(cyc, ls, gas) {
            Err(e) => outcomes.push(CycleOutcome::Refused(e)),
            Ok(None) => outcomes.push(CycleOutcome::NoProfit),
            Ok(Some(s)) => {
                if best.as_ref().map_or(true, |(_, b)| s.net_profit_wei > b.net_profit_wei) {
                    best = Some((ci, s.clone()));
                }
                outcomes.push(CycleOutcome::Sized(s));
            }
        }
    }
    (outcomes, best)
}

/// Optional hop identity: `poolId`, else `address`; canonical form is trimmed and ASCII-lowercased; empty means none.
fn hop_pool_id(v: &Value, what: &str) -> R<Option<String>> {
    let o = obj(v, what)?;
    let raw = match (field(o, "poolId"), field(o, "address")) {
        (Some(x), _) | (None, Some(x)) => x,
        (None, None) => return Ok(None),
    };
    let s = raw.as_str().ok_or_else(|| format!("{what}.poolId / address must be a string"))?;
    if s.len() > 128 {
        return refuse(format!("{what}.poolId / address exceeds 128 bytes"));
    }
    let id = s.trim().to_ascii_lowercase();
    Ok(if id.is_empty() { None } else { Some(id) })
}

fn parse_lenders(v: &Value, what: &str) -> R<Vec<Lender>> {
    let a = as_arr(v, what, 1, W67_MAX_LENDERS)?;
    let mut out = Vec::with_capacity(a.len());
    for (k, l) in a.iter().enumerate() {
        let o = obj(l, &format!("{what}[{k}]"))?;
        let kind_s = req(o, "kind")?.as_str().ok_or("lender kind must be a string")?;
        let kind = LENDER_KINDS.iter().position(|(n, _)| *n == kind_s).ok_or("unsupported flash source")?;
        let fee_bps = opt_u128(o, "feeBps", LENDER_KINDS[kind].1)?;
        if fee_bps > W67_BPS {
            return refuse("flash feeBps must be in [0, 10000]");
        }
        // JS `String(provider)`: absent -> "undefined", null -> "null".
        let provider = match o.get("provider") {
            None => "undefined".to_string(),
            Some(Value::Null) => "null".to_string(),
            Some(Value::String(s)) if s.len() <= 128 => s.clone(),
            Some(_) => return refuse("lender provider must be a string of at most 128 bytes"),
        };
        out.push(Lender { kind, fee_bps, capacity: as_u128(req(o, "capacity")?, "flash capacity")?, provider, index: k });
    }
    Ok(out)
}

fn sized_json(s: &Sized) -> Value {
    json!({
        "lenderIndex": s.lender_index.to_string(),
        "lenderKind": s.lender_kind,
        "borrowAmount": s.borrow_amount.to_string(),
        "expectedOut": s.expected_out.to_string(),
        "lotSize": s.lot_size.to_string(),
        "flashFee": s.flash_fee.to_string(),
        "grossProfitWei": s.gross_profit_wei.to_string(),
        "gasCostWei": s.gas_cost_wei.to_string(),
        "netProfitWei": s.net_profit_wei.to_string(),
        "priorityBidWei": s.priority_bid_wei.to_string(),
        "priorityFeePerGasWei": s.priority_fee_per_gas_wei.to_string(),
        "optimalityGapRaw": s.optimality_gap_raw.to_string(),
    })
}

/// Kernel 3 JSON entry. Global `{ cycles: [...], lenders, gasUnits, baseFeePerGasWei, l1DataFeeWei?, maxPriorityCapWei?,
/// maxTxCostWei?, rollingBudgetWei?, bidShareBps?, prefilter? }`; each cycle `{ hops: [venue x 2..4], maxBorrow,
/// weiNumerator, weiDenominator, lotSize?, gasUnits?, lenders? }`.
pub fn multihop_cycle_eval_and_size_json(input: &str) -> R<String> {
    let root = parse_root(input)?;
    let o = obj(&root, "cycle batch input")?;
    let lenders = parse_lenders(req(o, "lenders")?, "lenders")?;
    let gas = GasCfg {
        gas_units: as_u128(req(o, "gasUnits")?, "gasUnits")?,
        base_fee_per_gas_wei: as_u128(req(o, "baseFeePerGasWei")?, "baseFeePerGasWei")?,
        l1_data_fee_wei: opt_u128(o, "l1DataFeeWei", 0)?,
        max_priority_cap_wei: opt_u128(o, "maxPriorityCapWei", u128::MAX)?,
        max_tx_cost_wei: opt_u128(o, "maxTxCostWei", u128::MAX)?,
        rolling_budget_wei: opt_u128(o, "rollingBudgetWei", u128::MAX)?,
        bid_share_bps: opt_u128(o, "bidShareBps", 5_000)?,
    };
    if gas.gas_units == 0 || gas.base_fee_per_gas_wei == 0 {
        return refuse("gasUnits and baseFeePerGasWei must be positive");
    }
    if gas.bid_share_bps > W67_BPS {
        return refuse("bidShareBps must be in [0, 10000]");
    }
    let prefilter = field(o, "prefilter").map_or(Ok(true), |v| as_bool(v, "prefilter"))?;
    let cycles_v = as_arr(req(o, "cycles")?, "cycles", 1, W67_MAX_CYCLES)?;
    let mut cycles = Vec::with_capacity(cycles_v.len());
    for (ci, cv) in cycles_v.iter().enumerate() {
        let what = format!("cycles[{ci}]");
        let co = obj(cv, &what)?;
        let hops_v = as_arr(req(co, "hops")?, &format!("{what}.hops"), W67_MIN_HOPS, W67_MAX_HOPS)?;
        let hops = hops_v
            .iter()
            .enumerate()
            .map(|(h, v)| parse_venue(v, &format!("{what}.hops[{h}]")))
            .collect::<R<Vec<_>>>()?;
        let mut seen: Vec<String> = Vec::with_capacity(hops_v.len());
        let mut duplicate_pool = None;
        for (h, hv) in hops_v.iter().enumerate() {
            let Some(id) = hop_pool_id(hv, &format!("{what}.hops[{h}]"))? else { continue };
            if duplicate_pool.is_none() && seen.contains(&id) {
                duplicate_pool = Some(id.clone());
            }
            seen.push(id);
        }
        let lot_size = field(co, "lotSize").map(|v| as_u128(v, "lotSize")).transpose()?;
        if lot_size == Some(0) {
            return refuse(format!("{what}.lotSize must be >= 1"));
        }
        let gas_units = field(co, "gasUnits").map(|v| as_u128(v, "gasUnits")).transpose()?;
        if gas_units == Some(0) {
            return refuse(format!("{what}.gasUnits must be >= 1"));
        }
        cycles.push(Cycle {
            hops,
            max_borrow: as_u128(req(co, "maxBorrow")?, "maxBorrow")?,
            lot_size,
            wei_numerator: as_u128(req(co, "weiNumerator")?, "weiNumerator")?,
            wei_denominator: as_u128(req(co, "weiDenominator")?, "weiDenominator")?,
            gas_units,
            lenders: field(co, "lenders").map(|v| parse_lenders(v, &format!("{what}.lenders"))).transpose()?,
            duplicate_pool,
        });
    }
    let (outcomes, best) = multihop_cycle_eval_and_size(&cycles, &lenders, &gas, prefilter);
    let rows: Vec<Value> = outcomes
        .iter()
        .enumerate()
        .map(|(i, oc)| match oc {
            CycleOutcome::PrefilterReject => json!({ "index": i.to_string(), "status": "prefilter_reject" }),
            CycleOutcome::NoProfit => json!({ "index": i.to_string(), "status": "no_profit" }),
            CycleOutcome::Refused(e) => json!({ "index": i.to_string(), "status": "refused", "reason": e }),
            CycleOutcome::Sized(s) => json!({ "index": i.to_string(), "status": "sized", "sized": sized_json(s) }),
        })
        .collect();
    let best_v = match &best {
        None => Value::Null,
        Some((ci, s)) => {
            let mut v = sized_json(s);
            if let Some(m) = v.as_object_mut() {
                m.insert("cycleIndex".into(), Value::String(ci.to_string()));
            }
            v
        }
    };
    Ok(json!({ "best": best_v, "cycles": rows, "evaluated": cycles.len().to_string() }).to_string())
}

/// Every rule and constant a JS caller must share before dispatching to this build.
pub fn contract() -> String {
    let fields: [(&str, u128); 24] = [
        ("W67_A_PRECISION", W67_A_PRECISION as u128),
        ("W67_FEE_DENOMINATOR", W67_FEE_DENOMINATOR as u128),
        ("W67_MAX_ITERATIONS", W67_MAX_ITERATIONS as u128),
        ("W67_MIN_COINS", W67_MIN_COINS as u128),
        ("W67_MAX_COINS", W67_MAX_COINS as u128),
        ("W67_MAX_AMP_PRECISE", W67_MAX_AMP_PRECISE as u128),
        ("W67_MAX_FEE_1E10", W67_MAX_FEE_1E10 as u128),
        ("W67_MAX_OFFPEG_1E10", W67_MAX_OFFPEG_1E10 as u128),
        ("W67_MAX_SANE_POW10", W67_MAX_SANE_POW10 as u128),
        ("W67_MAX_SPLIT_VENUES", W67_MAX_SPLIT_VENUES as u128),
        ("W67_GOLDEN_NUM", W67_GOLDEN_NUM),
        ("W67_GOLDEN_DEN", W67_GOLDEN_DEN),
        ("W67_DEFAULT_GRID_POINTS", W67_DEFAULT_GRID_POINTS as u128),
        ("W67_DEFAULT_MAX_STEPS", W67_DEFAULT_MAX_STEPS as u128),
        ("W67_SCAN_WIDTH", W67_SCAN_WIDTH),
        ("W67_SEARCH_BUDGET", W67_SEARCH_BUDGET as u128),
        ("W67_EPS_BPS", W67_EPS_BPS),
        ("W67_STALL_SPLITS", W67_STALL_SPLITS as u128),
        ("W67_MIN_HOPS", W67_MIN_HOPS as u128),
        ("W67_MAX_HOPS", W67_MAX_HOPS as u128),
        ("W67_MAX_CYCLES", W67_MAX_CYCLES as u128),
        ("W67_MAX_LENDERS", W67_MAX_LENDERS as u128),
        ("W67_MAX_BORROW_BITS", W67_MAX_BORROW_BITS as u128),
        ("W67_JSON_ABI", 1),
    ];
    let mut text = format!("w67max_kernels/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

#[cfg(test)]
mod tests {
    use super::*;

    const E18: u128 = 1_000_000_000_000_000_000;

    /// xorshift64*: deterministic, dependency-free test randomness.
    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            let mut x = self.0;
            x ^= x >> 12;
            x ^= x << 25;
            x ^= x >> 27;
            self.0 = x;
            x.wrapping_mul(0x2545_F491_4F6C_DD1D)
        }
        fn u128(&mut self) -> u128 {
            ((self.next() as u128) << 64) | self.next() as u128
        }
        fn range(&mut self, lo: u128, hi: u128) -> u128 {
            lo + self.u128() % (hi - lo + 1)
        }
        fn pick<T: Copy>(&mut self, xs: &[T]) -> T {
            xs[(self.next() % xs.len() as u64) as usize]
        }
    }

    fn get<'a>(v: &'a Value, k: &str) -> &'a str {
        v[k].as_str().unwrap_or_else(|| panic!("missing {k} in {v}"))
    }

    // ------------------------------------------------------------------ big integers
    #[test]
    fn big_matches_u128_and_division_identity() {
        let mut r = Rng(0x1234_5678_9abc_def1);
        for _ in 0..20_000 {
            let a = r.u128() >> r.range(0, 127);
            let b = (r.u128() >> r.range(0, 127)).max(1);
            let (ba, bb) = (W::from_u128(a), W::from_u128(b));
            assert_eq!(ba.div(&bb).unwrap().to_u128(), Some(a / b));
            assert_eq!(ba.divrem(&bb).unwrap().1.to_u128(), Some(a % b));
            if let Some(s) = a.checked_add(b) {
                assert_eq!(ba.add(&bb).unwrap().to_u128(), Some(s));
            }
            assert_eq!(ba.add(&bb).unwrap().sub(&bb), Some(ba));
            if let Some(p) = a.checked_mul(b) {
                assert_eq!(ba.mul(&bb).unwrap().to_u128(), Some(p));
            }
            assert_eq!(ba.to_dec(), a.to_string());
            assert_eq!(W::parse_dec(&a.to_string()).unwrap(), ba);
        }
        // multi-limb: q * v + r == u and r < v at every width (exercises the Knuth add-back path)
        for _ in 0..5_000 {
            let mut u = C::ZERO;
            for _ in 0..r.range(1, 20) {
                u = u.mul(&C::from_u128(r.u128() | 1)).unwrap_or(u);
            }
            let mut v = C::from_u128(r.u128() | 1);
            for _ in 0..r.range(0, 4) {
                v = v.mul(&C::from_u64(r.next() | (1 << 63))).unwrap_or(v);
            }
            let Some((q, rem)) = u.divrem(&v) else { continue };
            assert!(rem < v);
            assert_eq!(q.mul(&v).unwrap().add(&rem).unwrap(), u);
        }
        assert_eq!(C::pow10(60).unwrap(), max_sane());
        assert!(C::from_u64(5).divrem(&C::ZERO).is_none());
        assert!(C::from_u64(5).divrem_u64(0).is_none());
        let m = W::from_u128(u128::MAX);
        assert!(m.mul(&m).unwrap().mul(&m).unwrap().mul(&m).is_none(), "a 512-bit product exceeds the 384-bit W");
        assert_eq!(mul_div_floor(u128::MAX, u128::MAX, u128::MAX), Some(u128::MAX));
        assert_eq!(mul_div_floor(1, 1, 0), None);
        assert_eq!(mul_div_ceil(u128::MAX, 2, 1), None);
        assert_eq!(ceil_div(u128::MAX, 2), Some(1u128 << 127));
        assert!(C::parse_dec("12a").is_none() && C::parse_dec("").is_none() && C::parse_dec("-1").is_none());
    }

    // ------------------------------------------------------------------ 1. Curve StableSwap-NG (vectors from stableswap_math.mjs)
    #[test]
    fn curve_bit_exact_vectors_from_js_twin() {
        let cases = [
            (
                r#"{"i":0,"j":1,"dx":"1000000000000000000000","xp":["1000000000000000000000000","1000000000000000000000000"],"amp":"200000","fee1e10":"4000000"}"#,
                ["999599500449525711807", "999999500249625562031", "399999800099850224", "4000000", "2000000000000000000000000", "999000000499750374437968", "1001000000000000000000000", "999000000499750374437968", "999599500449525711"],
            ),
            (
                r#"{"i":1,"j":0,"dx":"250000000000000000000000","xp":["3000000000000000000000000","700000000000000000000000"],"amp":"10000","fee1e10":"1000000","offpegFeeMultiplier":"50000000000"}"#,
                ["255775342439711154863498", "255809236575196124227006", "33894135484969363508", "1324977", "3688570799708924449639270", "2744190763424803875772993", "950000000000000000000000", "2744190763424803875772993", "1023101369758844619"],
            ),
            (
                r#"{"i":0,"j":2,"dx":"12345678","xp":["5000000000000000000000000","4900000000000000000000000","5100000000000000000000000"],"amp":"100000","fee1e10":"1000000","rates":["1000000000000000000000000000000","1000000000000000000","1000000000000000000000000000000"]}"#,
                ["12344685", "12345919", "1234", "1000000", "14999998001199546246285675", "5099987654080098306807413", "5000012345678000000000000", "5099987654080098306807413", "999919592079351435"],
            ),
            (
                r#"{"i":3,"j":1,"dx":"700000000","xp":["1000000000000000000000000000000","2000000000000000000000000000000","3000000000000000000000000000000","4000000000000000000000000000000"],"amp":"500000","fee1e10":"30000000","offpegFeeMultiplier":"20000000000","rates":["1000000000000000000","1000000000000000000","1000000000000000000","10000000000000000000000000000"]}"#,
                ["6976345876517028929", "6998576648783879784", "22230772266850855", "31764705", "9999686309864994927096176694285", "1999999999993001423351216120215", "4000000000007000000000000000000", "1999999999993001423351216120215", "996620839502432704"],
            ),
            // dxXp === 0 (dx * rates[i] / 1e18 floors to 0): zero output, never a phantom wei
            (
                r#"{"i":0,"j":1,"dx":"999999999999","xp":["1000000000000000000000000","1000000000000000000000000"],"rates":["1","1000000000000000000"],"amp":"200000"}"#,
                ["0", "0", "0", "0", "2000000000000000000000000", "1000000000000000000000000", "1000000000000000000000000", "1000000000000000000000000", "0"],
            ),
        ];
        let keys = ["dy", "dyBeforeFee", "feeAmount", "dynamicFee1e10", "D", "y", "newXpI", "newXpJ", "effectivePriceWad"];
        for (input, want) in cases {
            let out: Value = serde_json::from_str(&curve_stableswap_ng_quote_json(input).unwrap()).unwrap();
            for (k, w) in keys.iter().zip(want) {
                assert_eq!(get(&out, k), w, "{k} for {input}");
            }
        }
    }

    #[test]
    fn curve_refusals_and_ceil_safety() {
        let refuse_cases = [
            r#"{"i":0,"j":1,"dx":"1","xp":["0","1000"],"amp":"200000"}"#,
            r#"{"i":0,"j":0,"dx":"1","xp":["1000","1000"],"amp":"200000"}"#,
            r#"{"i":0,"j":1,"dx":"1","xp":["1000","1000","1000","1000","1000"],"amp":"200000"}"#,
            r#"{"i":0,"j":1,"dx":"1","xp":["1000","1000"],"amp":"99"}"#,
            r#"{"i":0,"j":1,"dx":"1","xp":["1000","1000"],"amp":"200000","fee1e10":"5000000001"}"#,
            r#"{"i":0,"j":1,"dx":1.5,"xp":["1000","1000"],"amp":"200000"}"#,
            r#"{"i":0,"j":1,"dx":"1e3","xp":["1000","1000"],"amp":"200000"}"#,
            r#"{"i":0,"j":1,"dx":"1","xp":["1000","1000"],"amp":"200000","rates":["0","1"]}"#,
            r#"{"i":0,"j":1,"dx":"1000000000000000000000000000000000000000000000000000000000001","xp":["1000","1000"],"amp":"200000"}"#,
            // JS computeD non-convergence: 10^30 vs 10^20 at A = 1
            r#"{"i":0,"j":1,"dx":"10000000000000000000000000000000000000000","xp":["1000000000000000000000000000000","100000000000000000000"],"amp":"100","fee1e10":"5000000000"}"#,
            r#"not json"#,
        ];
        for c in refuse_cases {
            assert!(curve_stableswap_ng_quote_json(c).is_err(), "must refuse {c}");
        }
        let nc = curve_stableswap_ng_quote_json(refuse_cases[9]).unwrap_err();
        assert!(nc.contains("did not converge"), "{nc}");
        // ceil safety: a 1-wei input on a balanced pool yields 0 (xp[j] <= y + 1), never a phantom wei
        let out: Value = serde_json::from_str(
            &curve_stableswap_ng_quote_json(r#"{"i":0,"j":1,"dx":"1","xp":["1000000000000000000000000","1000000000000000000000000"],"amp":"200000"}"#).unwrap(),
        )
        .unwrap();
        assert_eq!(get(&out, "dy"), "0");
        // dx === 0 returns 0 with D still computed
        let out: Value = serde_json::from_str(
            &curve_stableswap_ng_quote_json(r#"{"i":1,"j":0,"dx":"0","balances":["1000000000000000000000000","1000000000000"],"rates":["1000000000000000000","1000000000000000000000000000000"],"A":"2000","feePpm":"100"}"#).unwrap(),
        )
        .unwrap();
        assert_eq!(get(&out, "dy"), "0");
        assert_eq!(get(&out, "D"), "2000000000000000000000000");
    }

    #[test]
    fn curve_output_monotone_and_below_balance() {
        let mut r = Rng(77);
        for _ in 0..300 {
            let n = r.range(2, 4) as usize;
            let xp: Vec<C> = (0..n).map(|_| C::from_u128(r.range(E18, 10u128.pow(12) * E18))).collect();
            let pool = CurveNgPool { xp: xp.clone(), amp: r.pick(&[100, 20_000, 200_000, 100_000_000]), fee1e10: r.pick(&[0, 4_000_000]), offpeg1e10: r.pick(&[0, 20_000_000_000]), rates: None };
            let Ok(d) = curve_get_d(&pool.xp, pool.amp) else { continue };
            let mut prev = C::ZERO;
            for k in 1..6u128 {
                let dx = C::from_u128(k * 10u128.pow(k as u32 * 3));
                let Ok(q) = pool.quote_detailed(0, 1, &dx, Some(&d)) else { break };
                assert!(q.dy >= prev && q.dy < xp[1]);
                prev = q.dy;
            }
        }
    }

    // ------------------------------------------------------------------ venues for split / cycles
    fn v2(rin: u128, rout: u128, fee: u128) -> Value {
        json!({"kind":"v2","reserveIn":rin.to_string(),"reserveOut":rout.to_string(),"feePpm":fee.to_string()})
    }

    fn random_venue(r: &mut Rng, depth: u128) -> Value {
        match r.range(0, 2) {
            0 => v2(depth * r.range(1, 20), depth * r.range(1, 20), r.pick(&[0, 500, 3_000, 10_000])),
            1 => {
                let s0 = (1u128 << 96) / r.range(1, 4) * r.range(1, 4);
                let zero_for_one = r.range(0, 1) == 0;
                let step = s0 / r.range(100, 1_000);
                let t = if zero_for_one { s0 - step } else { s0 + step };
                json!({"kind":"v4","sqrtPriceX96":s0.to_string(),"liquidity":(depth * r.range(1, 50)).to_string(),"zeroForOne":zero_for_one,
                       "feePpm":"3000","ticks":[{"sqrtPriceX96":t.to_string(),"liquidityNet":"0"}]})
            }
            _ => json!({"kind":"curve","i":0,"j":1,"xp":[(depth * r.range(5, 15)).to_string(),(depth * r.range(5, 15)).to_string()],
                        "amp":r.pick(&[1_000u64, 20_000, 200_000]).to_string(),"fee1e10":"4000000"}),
        }
    }

    #[test]
    fn split_matches_js_vector() {
        let input = json!({"amountIn":(400_000 * E18).to_string(),"pools":[
            v2(3_000_000 * E18, 3_010_000 * E18, 3_000), v2(1_000_000 * E18, 1_002_000 * E18, 500),
            {"kind":"curve","i":0,"j":1,"xp":[(2_000_000 * E18).to_string(),(2_000_000 * E18).to_string()],"amp":"200000","fee1e10":"4000000"}]});
        let out: Value = serde_json::from_str(&split_swap_waterfill_quote_json(&input.to_string()).unwrap()).unwrap();
        assert_eq!(get(&out, "totalOut"), "399800159277143355023615");
        assert_eq!(out["allocations"], json!(["1412583574138009486640", "1057720144200733841759", "397529696281661256671601"]));
        assert_eq!(out["outputs"], json!(["1412377270950104211012", "1058186960665097032096", "397329595045528153780507"]));
        assert_eq!(get(&out, "singleBestOut"), "399798377097538584023583");
        assert_eq!(get(&out, "singleBestIndex"), "2");
    }

    #[test]
    fn split_200_case_dominance_fuzz() {
        let mut r = Rng(0xfeed_beef);
        let mut feasible = 0;
        for case in 0..200 {
            let k = r.pick(&[2usize, 2, 3, 4, 5, 8, 16]);
            let depth = 10u128.pow(r.range(20, 27) as u32);
            let pools: Vec<Value> = (0..k).map(|_| random_venue(&mut r, depth)).collect();
            let venues: Vec<Venue> = pools.iter().map(|p| parse_venue(p, "p").unwrap()).collect();
            let amount = depth / r.range(1, 1_000) + r.range(0, 1_000);
            let res = split_swap_waterfill(amount, &venues, 12, 28).unwrap();
            let Some(q) = res else { continue };
            feasible += 1;
            assert_eq!(q.allocations.iter().sum::<u128>(), amount, "case {case}: sum(allocations) == amount");
            for (i, v) in venues.iter().enumerate() {
                assert_eq!(q.outputs[i], v.quote(q.allocations[i]).unwrap(), "case {case}: outputs are the venues' own quotes");
                if let Some(direct) = v.quote(amount) {
                    assert!(q.total_out >= W::from_u128(direct), "case {case}: split below single pool {i}");
                }
            }
            if let Some(sb) = q.single_best_out {
                assert!(q.total_out >= W::from_u128(sb));
            }
        }
        assert!(feasible >= 150, "fuzz must exercise feasible splits ({feasible})");
    }

    #[test]
    fn split_extremes_never_panic() {
        let huge = u128::MAX;
        let pools = vec![
            parse_venue(&v2(huge, huge, 0), "a").unwrap(),
            parse_venue(&v2(1, huge, 999_999), "b").unwrap(),
            parse_venue(&json!({"kind":"curve","i":0,"j":1,"xp":["1","1000000000000000000000000000000000000000000000000000000000000"],"amp":"100"}), "c").unwrap(),
            parse_venue(&json!({"kind":"v4","sqrtPriceX96":"4295128739","liquidity":"0","zeroForOne":true,"feePpm":"3000"}), "d").unwrap(),
        ];
        for amount in [0, 1, 2, huge / 2, huge - 1, huge] {
            let _ = split_swap_waterfill(amount, &pools, 12, 28);
            let _ = split_swap_waterfill(amount, &pools[..2], 0, 0);
            let _ = split_swap_waterfill(amount, &pools[2..], 64, 1_024);
        }
        // dead (0-output) and boundary-locked pools are skipped, the live pool takes everything
        let dead = vec![
            parse_venue(&json!({"kind":"v4","sqrtPriceX96":"4295128740","liquidity":"1000","zeroForOne":true,"feePpm":"3000"}), "locked").unwrap(),
            parse_venue(&v2(E18, 1, 3_000), "dust").unwrap(),
            parse_venue(&v2(1_000 * E18, 1_000 * E18, 3_000), "live").unwrap(),
        ];
        let q = split_swap_waterfill(E18, &dead, 12, 28).unwrap().unwrap();
        assert_eq!(q.allocations, vec![0, 0, E18]);
        assert!(split_swap_waterfill(E18, &[], 12, 28).is_err());
        let refuse = [
            r#"{"amountIn":"1","pools":[{"kind":"v2","reserveIn":"0","reserveOut":"5"}]}"#,
            r#"{"amountIn":"1","pools":[{"kind":"v2","reserveIn":"5","reserveOut":"5","feePpm":"1000000"}]}"#,
            r#"{"amountIn":"340282366920938463463374607431768211456","pools":[{"kind":"v2","reserveIn":"5","reserveOut":"5"}]}"#,
            r#"{"amountIn":"1","pools":[{"kind":"uni","reserveIn":"5","reserveOut":"5"}]}"#,
            r#"{"amountIn":"1","pools":[{"kind":"v4","sqrtPriceX96":"79228162514264337593543950336","liquidity":"1","zeroForOne":true,"ticks":[{"sqrtPriceX96":"79228162514264337593543950337","liquidityNet":"0"}]}]}"#,
            r#"{"amountIn":"1","pools":[]}"#,
        ];
        for c in refuse {
            assert!(split_swap_waterfill_quote_json(c).is_err(), "must refuse {c}");
        }
    }

    // ------------------------------------------------------------------ 3. multi-hop cycles
    fn dai_usdc_wbtc_dai() -> Value {
        json!({
            "hops": [
                {"kind":"curve","i":0,"j":1,"balances":[(50_000_000 * E18).to_string(),"50000000000000"],"rates":[E18.to_string(),"1000000000000000000000000000000"],"A":"2000","fee1e10":"1000000"},
                v2(30_000_000_000_000, 50_000_000_000, 500),
                v2(40_000_000_000, 24_144_000 * E18, 500),
            ],
            "maxBorrow": (2_000_000 * E18).to_string(),
            "weiNumerator": E18.to_string(),
            "weiDenominator": (3_000 * E18).to_string(),
        })
    }

    fn batch(cycles: Vec<Value>) -> Value {
        json!({"cycles":cycles,"lenders":[{"kind":"AAVE","capacity":"1000000000000000000000000000000"},
               {"kind":"BALANCER","capacity":(300_000 * E18).to_string()},{"kind":"MORPHO","capacity":"1000000000000000000000000000000","feeBps":"1"}],
               "gasUnits":"450000","baseFeePerGasWei":"5000000000","l1DataFeeWei":"0","bidShareBps":"5000"})
    }

    #[test]
    fn dai_usdc_wbtc_dai_mixed_decimal_cycle_matches_js_twin() {
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&batch(vec![dai_usdc_wbtc_dai()]).to_string()).unwrap()).unwrap();
        let b = &out["best"];
        // PR #759 search (one-raw-unit lattice): vs the old 4,096-lot grid's 32592.77 DAI it nets 11,236,956,400 wei more.
        let want = [
            ("cycleIndex", "0"), ("lenderIndex", "1"), ("lenderKind", "BALANCER"), ("borrowAmount", "32619090267697483105592"),
            ("expectedOut", "32698784203801745400500"), ("lotSize", "1"), ("flashFee", "0"),
            ("grossProfitWei", "26564645368087431"), ("gasCostWei", "2250000000000000"), ("netProfitWei", "24314645368087431"),
            ("priorityBidWei", "12157322684043715"), ("priorityFeePerGasWei", "27016272631"),
        ];
        for (k, w) in want {
            assert_eq!(get(b, k), w, "{k}");
        }
    }

    #[test]
    fn exact_rational_prefilter_beats_wad_truncation() {
        // DAI(18) -> USDC(6) -> DAI(18) with a 1e-12 relative edge: per-hop WAD rates floor DAI->USDC to exactly 1e6,
        // so a WAD product says "not profitable"; the exact rational keeps the edge.
        let hops = vec![
            parse_venue(&v2(10u128.pow(24), 10u128.pow(12) + 1, 0), "a").unwrap(),
            parse_venue(&v2(10u128.pow(12), 10u128.pow(24), 0), "b").unwrap(),
        ];
        let (num, den) = cycle_marginal_rational(&hops).unwrap();
        assert!(num > den);
        let wad_a = mul_div_floor(10u128.pow(12) + 1, E18, 10u128.pow(24)).unwrap(); // floor -> 1_000_000
        let wad_b = mul_div_floor(10u128.pow(24), E18, 10u128.pow(12)).unwrap();
        assert_eq!(wad_a, 1_000_000);
        assert!(mul_div_floor(wad_a, wad_b, E18).unwrap() <= E18, "the WAD product truncates the edge away");
        // the mainnet mixed-decimal cycle passes; its mirror (edge reversed) is rejected
        let good: Vec<Venue> = dai_usdc_wbtc_dai()["hops"].as_array().unwrap().iter().map(|h| parse_venue(h, "h").unwrap()).collect();
        let (n, d) = cycle_marginal_rational(&good).unwrap();
        assert!(n > d);
        let bad = vec![good[0].clone(), good[1].clone(), parse_venue(&v2(40_000_000_000, 23_900_000 * E18, 500), "h").unwrap()];
        let (n, d) = cycle_marginal_rational(&bad).unwrap();
        assert!(n <= d);
    }

    #[test]
    fn cycle_batch_picks_strict_best_and_fails_closed() {
        let mut weak = dai_usdc_wbtc_dai();
        weak["hops"][2] = v2(40_000_000_000, 24_100_000 * E18, 500);
        let mut rejected = dai_usdc_wbtc_dai();
        rejected["hops"][2] = v2(40_000_000_000, 23_000_000 * E18, 500);
        let mut too_big = dai_usdc_wbtc_dai();
        too_big["maxBorrow"] = json!(((1u128 << 120) + 1).to_string());
        let mut lots = dai_usdc_wbtc_dai();
        lots["lotSize"] = json!("1");
        let mut gas_ovf = dai_usdc_wbtc_dai();
        gas_ovf["gasUnits"] = json!(u128::MAX.to_string());
        let cycles = vec![weak, dai_usdc_wbtc_dai(), rejected, too_big, lots, gas_ovf, dai_usdc_wbtc_dai()];
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&batch(cycles).to_string()).unwrap()).unwrap();
        let st: Vec<&str> = out["cycles"].as_array().unwrap().iter().map(|c| get(c, "status")).collect();
        // lotSize 1 is the default lattice now (no lot-count ceiling), so it sizes identically to cycle 1.
        assert_eq!(st, ["sized", "sized", "prefilter_reject", "refused", "sized", "no_profit", "sized"]);
        assert_eq!(out["cycles"][4]["sized"], out["cycles"][1]["sized"]);
        assert_eq!(get(&out["best"], "cycleIndex"), "1", "strictly best net; ties keep the earlier cycle");
        let n0: i128 = get(&out["cycles"][0]["sized"], "netProfitWei").parse().unwrap();
        let n1: i128 = get(&out["best"], "netProfitWei").parse().unwrap();
        assert!(n1 > n0 && n0 > 0);
        // whole-call refusals: bad lender kind, 1-hop cycle, float input, zero gas
        let mut b = batch(vec![dai_usdc_wbtc_dai()]);
        b["lenders"][0]["kind"] = json!("DYDX");
        assert!(multihop_cycle_eval_and_size_json(&b.to_string()).is_err());
        let mut b = batch(vec![dai_usdc_wbtc_dai()]);
        b["cycles"][0]["hops"] = json!([v2(1, 1, 0)]);
        assert!(multihop_cycle_eval_and_size_json(&b.to_string()).is_err());
        let mut b = batch(vec![dai_usdc_wbtc_dai()]);
        b["baseFeePerGasWei"] = json!(1.5);
        assert!(multihop_cycle_eval_and_size_json(&b.to_string()).is_err());
        let mut b = batch(vec![dai_usdc_wbtc_dai()]);
        b["gasUnits"] = json!("0");
        assert!(multihop_cycle_eval_and_size_json(&b.to_string()).is_err());
    }

    #[test]
    fn cycle_fuzz_never_panics_and_respects_bounds() {
        let mut r = Rng(0xc0ffee);
        for _ in 0..60 {
            let depth = 10u128.pow(r.range(20, 26) as u32);
            let hops: Vec<Value> = (0..r.range(2, 4)).map(|_| random_venue(&mut r, depth)).collect();
            let max_borrow = depth / r.range(1, 100) + 1;
            let cyc = json!({"hops":hops,"maxBorrow":max_borrow.to_string(),"weiNumerator":"1","weiDenominator":"1"});
            let mut b = batch(vec![cyc]);
            b["prefilter"] = json!(r.range(0, 1) == 0);
            b["baseFeePerGasWei"] = json!("1");
            b["gasUnits"] = json!("1");
            let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&b.to_string()).unwrap()).unwrap();
            if let Some(s) = out["cycles"][0].get("sized") {
                let borrow: u128 = get(s, "borrowAmount").parse().unwrap();
                assert!(borrow >= 1 && borrow <= max_borrow);
                assert!(get(s, "netProfitWei").parse::<i128>().unwrap() > 0);
            }
        }
    }

    // ------------------------------------------------------------------ PR #724 review regressions (P0-1 .. P2-8)
    fn dead_v4() -> Value {
        json!({"kind":"v4","sqrtPriceX96":(1u128 << 96).to_string(),"liquidity":"0","zeroForOne":true,"feePpm":"3000"})
    }

    #[test]
    fn p0_1_split_at_u128_max_with_dead_pool_terminates() {
        let live = parse_venue(&v2(10u128.pow(30), 10u128.pow(30), 3_000), "live").unwrap();
        let dead = parse_venue(&dead_v4(), "dead").unwrap();
        assert_eq!(dead.quote(1), None);
        // k = 2: lo == hi == u128::MAX inside optimize_two (debug used to panic on lo + 1, release looped forever)
        let q = split_swap_waterfill(u128::MAX, &[live.clone(), dead.clone()], 12, 28).unwrap().unwrap();
        assert_eq!(q.allocations, vec![u128::MAX, 0]);
        assert_eq!(q.outputs[0], live.quote(u128::MAX).unwrap());
        // k = 3: water-fill + pairwise refinement on the same edge
        let q = split_swap_waterfill(u128::MAX, &[dead.clone(), live.clone(), dead], 12, 28).unwrap().unwrap();
        assert_eq!(q.allocations, vec![0, u128::MAX, 0]);
        let out: Value = serde_json::from_str(
            &split_swap_waterfill_quote_json(&json!({"amountIn":u128::MAX.to_string(),"pools":[v2(10u128.pow(30), 10u128.pow(30), 3_000), dead_v4()]}).to_string()).unwrap(),
        )
        .unwrap();
        assert_eq!(out["allocations"], json!([u128::MAX.to_string(), "0"]));
    }

    #[test]
    fn p1_2_v2_quote_exact_beyond_256_bit_numerator() {
        let (r_in, r_out, fee) = (10u128.pow(36), 10u128.pow(36) + 7, 3_000u128);
        let venue = parse_venue(&v2(r_in, r_out, fee), "deep").unwrap();
        for amount in [10u128.pow(36), u128::MAX, 10u128.pow(35) + 12_345] {
            // amount * 997000 * reserveOut needs up to ~276 bits; recompute it at 1792 bits
            let net = C::from_u128(amount).mul(&C::from_u128(W67_PPM - fee)).unwrap();
            let want = net
                .mul(&C::from_u128(r_out))
                .unwrap()
                .div(&C::from_u128(r_in).mul(&C::from_u128(W67_PPM)).unwrap().add(&net).unwrap())
                .unwrap()
                .to_u128();
            assert!(want.is_some());
            assert_eq!(venue.quote(amount), want, "amount {amount}");
        }
        let q = split_swap_waterfill(10u128.pow(36), &[venue.clone(), parse_venue(&v2(r_in, r_out, 500), "b").unwrap()], 12, 28)
            .unwrap()
            .unwrap();
        assert_eq!(q.allocations.iter().sum::<u128>(), 10u128.pow(36));
        assert!(q.outputs.iter().all(|o| *o > 0));
    }

    #[test]
    fn p1_3_v4_prefilter_walks_to_first_active_liquidity() {
        let s0 = 1u128 << 96;
        let keep = P::from_u128(W67_PPM - 3_000);
        // liquidity 0 at s0 with a tick AT s0 that activates 1e24 (zeroForOne subtracts a negative net)
        let at_s0 = parse_venue(
            &json!({"kind":"v4","sqrtPriceX96":s0.to_string(),"liquidity":"0","zeroForOne":true,"feePpm":"3000",
                    "ticks":[{"sqrtPriceX96":s0.to_string(),"liquidityNet":"-1000000000000000000000000"}]}),
            "a",
        )
        .unwrap();
        assert!(at_s0.quote(10u128.pow(18)).unwrap() > 0, "the pool does trade");
        let (n, _) = at_s0.marginal_rate().unwrap();
        assert_eq!(n, P::from_u128(s0).mul(&P::from_u128(s0)).unwrap().mul(&keep).unwrap());
        // liquidity 0 with the first active tick further down: the marginal price is that tick's
        let s1 = s0 - s0 / 100;
        let ahead = parse_venue(
            &json!({"kind":"v4","sqrtPriceX96":s0.to_string(),"liquidity":"0","zeroForOne":true,"feePpm":"3000",
                    "ticks":[{"sqrtPriceX96":s1.to_string(),"liquidityNet":"-1000000000000000000000000"}]}),
            "b",
        )
        .unwrap();
        let (n, _) = ahead.marginal_rate().unwrap();
        assert_eq!(n, P::from_u128(s1).mul(&P::from_u128(s1)).unwrap().mul(&keep).unwrap());
        // no liquidity anywhere, and a locked pool: dead at the margin
        assert_eq!(parse_venue(&dead_v4(), "c").unwrap().marginal_rate().unwrap().0, P::ZERO);
        let locked = parse_venue(&json!({"kind":"v4","sqrtPriceX96":s0.to_string(),"liquidity":"5","zeroForOne":true,"feePpm":"3000",
                                         "sqrtPriceLimitX96":s0.to_string()}), "d").unwrap();
        assert_eq!(locked.marginal_rate().unwrap().0, P::ZERO);
        // a profitable cycle through the liquidity-0 pool is no longer pre-filter rejected
        let cyc = json!({"hops":[
            {"kind":"v4","sqrtPriceX96":s0.to_string(),"liquidity":"0","zeroForOne":true,"feePpm":"500",
             "ticks":[{"sqrtPriceX96":s0.to_string(),"liquidityNet":"-1000000000000000000000000"}]},
            v2(10u128.pow(27), 10u128.pow(27) + 10u128.pow(25), 500)],
            "maxBorrow":(1_000 * E18).to_string(),"weiNumerator":"1","weiDenominator":"1"});
        let mut b = batch(vec![cyc]);
        b["gasUnits"] = json!("1");
        b["baseFeePerGasWei"] = json!("1");
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&b.to_string()).unwrap()).unwrap();
        assert_eq!(get(&out["cycles"][0], "status"), "sized");
    }

    #[test]
    fn p1_4_offpeg_rebalancing_curve_prefilter_is_sound() {
        let xp = [2_000_000 * E18, 8_000_000 * E18];
        let curve = json!({"kind":"curve","i":0,"j":1,"xp":[xp[0].to_string(),xp[1].to_string()],"amp":"100000",
                           "fee1e10":"100000000","offpegFeeMultiplier":"100000000000"});
        // back leg priced between the old zero-size-dynamic-fee bound and the real 75k-swap average (built in JS)
        let back = v2(10u128.pow(36), 1_012_023_739_409_917_026_480_598_805_101_370_874, 0);
        let hops = vec![parse_venue(&curve, "c").unwrap(), parse_venue(&back, "v").unwrap()];
        let (n, d) = cycle_marginal_rational(&hops).unwrap();
        assert!(n > d, "sound pre-filter keeps the cycle");
        // the old rule (zero-size dynamic fee) rejected it
        let Venue::Curve { pool, d: dd, .. } = &hops[0] else { unreachable!() };
        let old_fee = curve_dynamic_fee(&pool.xp[0], &pool.xp[1], pool.fee1e10, pool.offpeg1e10).unwrap();
        assert!(old_fee > C::from_u64(pool.fee1e10));
        let dd = dd.as_ref().unwrap().resize::<96>().unwrap();
        let (x0, x1) = (P::from_u128(xp[0]), P::from_u128(xp[1]));
        let mut g = P::from_u64(100_000 * 8);
        g = g.mul(&x0).unwrap().mul(&x1).unwrap();
        let h = P::from_u64(100).mul(&dd).unwrap().mul(&dd).unwrap().mul(&dd).unwrap();
        let keep_old = P::from_u64(W67_FEE_DENOMINATOR - old_fee.to_u128().unwrap() as u64);
        let (bn, bd) = hops[1].marginal_rate().unwrap();
        let old_num = x1.mul(&g.mul(&x0).unwrap().add(&h).unwrap()).unwrap().mul(&keep_old).unwrap().mul(&bn).unwrap();
        let old_den = x0.mul(&g.mul(&x1).unwrap().add(&h).unwrap()).unwrap().mul(&P::from_u64(W67_FEE_DENOMINATOR)).unwrap().mul(&bd).unwrap();
        assert!(old_num <= old_den, "the old pre-filter rejected a profitable cycle");
        let cyc = json!({"hops":[curve, back],"maxBorrow":(1_000_000 * E18).to_string(),"weiNumerator":"1","weiDenominator":"1"});
        let input = json!({"cycles":[cyc],"lenders":[{"kind":"BALANCER","capacity":"1000000000000000000000000000000"}],"gasUnits":"1","baseFeePerGasWei":"1"});
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&input.to_string()).unwrap()).unwrap();
        assert_eq!(get(&out["best"], "netProfitWei"), "821127422275682538460");
    }

    #[test]
    fn p2_5_v4_requires_fee_ppm() {
        let e = parse_venue(&json!({"kind":"v4","sqrtPriceX96":(1u128 << 96).to_string(),"liquidity":"1","zeroForOne":true}), "x").unwrap_err();
        assert!(e.contains("feePpm"), "{e}");
    }

    #[test]
    fn p2_6_provider_null_and_absent_sort_like_js_string() {
        // two identical MORPHO lenders: JS sorts String(null) = "null" before String(undefined) = "undefined"
        let mut b = batch(vec![dai_usdc_wbtc_dai()]);
        b["lenders"] = json!([{"kind":"MORPHO","capacity":(300_000 * E18).to_string()},
                              {"kind":"MORPHO","capacity":(300_000 * E18).to_string(),"provider":null}]);
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&b.to_string()).unwrap()).unwrap();
        assert_eq!(get(&out["best"], "lenderIndex"), "1");
        let ls = parse_lenders(&b["lenders"], "l").unwrap();
        assert_eq!((ls[0].provider.as_str(), ls[1].provider.as_str()), ("undefined", "null"));
    }

    #[test]
    fn p2_7_max_borrow_message_names_the_real_bound() {
        let mut c = dai_usdc_wbtc_dai();
        c["maxBorrow"] = json!((1u128 << 120).to_string());
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&batch(vec![c]).to_string()).unwrap()).unwrap();
        assert_eq!(get(&out["cycles"][0], "status"), "refused");
        assert!(get(&out["cycles"][0], "reason").contains("[1, 2^120 - 1]"));
        let mut c = dai_usdc_wbtc_dai();
        c["maxBorrow"] = json!(((1u128 << 120) - 1).to_string());
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&batch(vec![c]).to_string()).unwrap()).unwrap();
        assert_ne!(get(&out["cycles"][0], "status"), "refused");
    }

    #[test]
    fn p2_8_duplicate_pool_ids_refuse_the_cycle() {
        let with_ids = |a: &str, b: &str, c: &str| {
            let mut cyc = dai_usdc_wbtc_dai();
            cyc["hops"][0]["poolId"] = json!(a);
            cyc["hops"][1]["address"] = json!(b);
            cyc["hops"][2]["poolId"] = json!(c);
            cyc
        };
        let cycles = vec![
            with_ids("0xAbC", "0xdef", " 0xabc "), // poolId repeats after trim + lowercase
            with_ids("0xabc", "0xdef", "0x123"),   // distinct ids: priced normally
            with_ids("", "0xdef", ""),             // empty ids are ignored
        ];
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&batch(cycles).to_string()).unwrap()).unwrap();
        let st: Vec<&str> = out["cycles"].as_array().unwrap().iter().map(|c| get(c, "status")).collect();
        assert_eq!(st, ["refused", "sized", "sized"]);
        assert!(get(&out["cycles"][0], "reason").contains("0xabc"));
        let mut bad = dai_usdc_wbtc_dai();
        bad["hops"][0]["poolId"] = json!(7);
        assert!(multihop_cycle_eval_and_size_json(&batch(vec![bad]).to_string()).is_err());
    }

    // ------------------------------------------------------------------ PR #759 capacity-independent sizer
    const E6: u128 = 1_000_000;

    fn cpmm_cycle(cap: u128) -> Value {
        // the audit's CPMM pair (USDC -> ETH 40M/13k, ETH -> USDC 13k/41M, 5 bp each) on one Morpho source of `cap`
        json!({
            "hops": [v2(40_000_000 * E6, 13_000 * E18, 500), v2(13_000 * E18, 41_000_000 * E6, 500)],
            "maxBorrow": "1000000000000000000000000000000", "weiNumerator": (1_000_000_000_000u128 / 3_000).to_string(),
            "weiDenominator": "1", "lenders": [{"kind":"MORPHO","provider":"0x01","capacity":cap.to_string()}],
        })
    }

    fn sized_of(cycles: Vec<Value>) -> Vec<Value> {
        let b = json!({"cycles":cycles,"lenders":[{"kind":"AAVE","capacity":"1"}],"gasUnits":"400000","baseFeePerGasWei":"1000000000","prefilter":false});
        let out: Value = serde_json::from_str(&multihop_cycle_eval_and_size_json(&b.to_string()).unwrap()).unwrap();
        out["cycles"].as_array().unwrap().iter().map(|c| c["sized"].clone()).collect()
    }

    #[test]
    fn sizer_finds_the_optimum_at_any_capacity() {
        // the old 4,096-lot grid returned nothing at $2B (its first lot was $488k); the optimum sits near $238k
        let caps = [1_000_000 * E6, 10_000_000 * E6, 100_000_000 * E6, 1_000_000_000 * E6, 2_000_000_000 * E6, 2_550_000_000 * E6];
        let sized = sized_of(caps.iter().map(|&c| cpmm_cycle(c)).collect());
        let hops: Vec<Venue> = cpmm_cycle(1)["hops"].as_array().unwrap().iter().map(|h| parse_venue(h, "h").unwrap()).collect();
        let profit = |x: u128| chain_quote(&hops, x).unwrap() as i128 - x as i128;
        for (s, cap) in sized.iter().zip(caps) {
            let x: u128 = get(s, "borrowAmount").parse().unwrap();
            assert!(x > 230_000 * E6 && x < 245_000 * E6 && x <= cap, "borrow {x}");
            assert_eq!(get(s, "lotSize"), "1");
            // a local optimum at one-raw-unit resolution, and at least as good as $1 and $1k either side
            for d in [1, E6, 1_000 * E6] {
                assert!(profit(x) >= profit(x - d) && profit(x) >= profit(x + d), "borrow {x} not optimal at +/-{d}");
            }
        }
        // the found profit is the same to within 4 raw units for every capacity (capacity independence)
        let p: Vec<i128> = sized.iter().map(|s| profit(get(s, "borrowAmount").parse().unwrap())).collect();
        let (lo, hi) = (*p.iter().min().unwrap(), *p.iter().max().unwrap());
        assert!(hi - lo <= 4, "profits {p:?}");
    }

    #[test]
    fn sizer_caps_the_search_at_the_last_quotable_size() {
        // V4 USDC -> USDT at tick 60 with two verified ticks and a limit at tick 52 (~$36k fillable), deep 1:1 exit
        let tick = |t: i32| crate::stage_kernels::cl_sqrt_ratio_at_tick(t).unwrap(); // Uniswap TickMath, as tickToSqrtPriceX96
        let v4 = json!({"kind":"v4","sqrtPriceX96":tick(60).to_string(),"liquidity":(89 * 1_000_000_000_000u128).to_string(),
            "feePpm":"100","zeroForOne":true,"sqrtPriceLimitX96":(tick(52) + 1).to_string(),
            "ticks":[{"sqrtPriceX96":tick(58).to_string(),"liquidityNet":"-10000000000000"},
                     {"sqrtPriceX96":tick(55).to_string(),"liquidityNet":"-5000000000000"}]});
        let exit = v2(5_000_000_000 * E6, 5_000_000_000 * E6, 100);
        let hops = vec![parse_venue(&v4, "v4").unwrap(), parse_venue(&exit, "exit").unwrap()];
        let (mut lo, mut hi) = (1u128, 2_000_000_000 * E6);
        while lo + 1 < hi {
            let mid = lo + (hi - lo) / 2;
            if chain_quote(&hops, mid).is_none() { hi = mid } else { lo = mid }
        }
        assert!(lo < 60_000 * E6 && chain_quote(&hops, lo + 1).is_none());
        let caps = [100_000_000 * E6, 1_000_000_000 * E6, 2_000_000_000 * E6];
        let cyc = |cap: u128| json!({"hops":[v4.clone(), exit.clone()],"maxBorrow":"1000000000000000000000000000000",
            "weiNumerator":"333333333","weiDenominator":"1","lenders":[{"kind":"MORPHO","capacity":cap.to_string()}]});
        for s in sized_of(caps.iter().map(|&c| cyc(c)).collect()) {
            let x: u128 = get(&s, "borrowAmount").parse().unwrap();
            // rounding makes the last raw units a plateau: the smallest amount with the frontier's profit wins the tie
            assert!(x <= lo && x + 1_000 >= lo, "borrow {x} vs frontier {lo}");
            assert!(chain_quote(&hops, x).unwrap() as i128 - x as i128 >= chain_quote(&hops, lo).unwrap() as i128 - lo as i128);
        }
    }

    #[test]
    fn sizer_explicit_lot_size_stays_on_its_lattice_beyond_4096_lots() {
        let mut c = cpmm_cycle(2_000_000_000 * E6);
        c["lotSize"] = json!((1_000 * E6).to_string()); // 2,000,000 lots: the old grid refused this
        let s = &sized_of(vec![c])[0];
        let x: u128 = get(s, "borrowAmount").parse().unwrap();
        assert_eq!(x % (1_000 * E6), 0);
        assert_eq!(get(s, "lotSize"), (1_000 * E6).to_string());
        assert!(x > 230_000 * E6 && x < 245_000 * E6);
    }

    #[test]
    fn sizer_skips_a_losing_lender_whose_loss_overflows_to_wei() {
        // review r1 (#760): lender 0 loses on a coarse lattice (|loss| * weiNumerator > i128::MAX); it must be
        // skipped like JS does, so lender 1 still sizes instead of the whole cycle being refused.
        let mut c = cpmm_cycle(1);
        c["weiNumerator"] = json!("333333333");
        c["lotSize"] = json!((600_000_000_000_000_000_000_000_000_000u128).to_string());
        c["lenders"] = json!([{"kind":"UNIV4","provider":"0x01","capacity":"1000000000000000000000000000000"},
                              {"kind":"MORPHO","provider":"0x02","capacity":(238_000 * E6).to_string()}]);
        let s = &sized_of(vec![c])[0];
        assert_eq!(get(s, "lenderKind"), "MORPHO");
        assert_eq!(get(s, "borrowAmount"), (238_000 * E6).to_string());
    }

    /// One 0 bp lender's lattice search (one-unit lattice, weiNumerator = weiDenominator = 1) on a raw quote:
    /// `(borrow, raw profit, distinct quotes, certified gap)`, the JS `sizeFlashloan` search on the same quote.
    fn lattice_search(cap: u128, gas: u128, quote: impl FnMut(u128) -> Option<u128>) -> (u128, Option<i128>, usize, u128) {
        let mut q = QuoteCache::new(quote);
        let mut s = LatticeSearch::new(&mut q, 1, cap, 0, false, Some(gas + 1), 1, None);
        s.run(cap).unwrap();
        let (a, p, upper) = (s.best_amount, s.best_profit, s.upper().unwrap());
        let gap = match p {
            Some(v) if upper > Bound::of(v) => {
                if v >= 0 { upper.mag - v as u128 } else { upper.mag + v.unsigned_abs() }
            }
            _ => 0,
        };
        (a, p, q.cache.len(), gap)
    }

    fn lattice_best(cap: u128, gas: u128, quote: impl FnMut(u128) -> Option<u128>) -> (u128, Option<i128>, usize) {
        let (a, p, n, _) = lattice_search(cap, gas, quote);
        (a, p, n)
    }

    #[test]
    fn sizer_review_759_non_concave_monotone_quotes_are_exact() {
        // dust zero-profit plateau on [1, 1024], peak at 1536 (the geometric-seed head returned null)
        let dust = |x: u128| Some(if x <= 1024 { x } else if x <= 1536 { 1024 + 2 * (x - 1024) } else { 2048 });
        let (a, p, _) = lattice_best(100_000, 10, dust);
        assert_eq!((a, p), (1536, Some(512)));
        // flat profit plateau on [2048, 3000] before the 3500 peak (head kept 2048)
        let flat = |x: u128| {
            let p = if x <= 2048 { x * 100 / 2048 } else if x <= 3000 { 100 } else if x <= 3500 { 100 + (x - 3000) * 550 / 500 }
                else if x <= 4096 { 650 - (x - 3500) * 590 / 596 } else if x <= 8192 { 60 - (x - 4096) * 60 / 4096 } else { 0 };
            Some(x + p)
        };
        let (a, p, _) = lattice_best(100_000, 10, flat);
        assert_eq!((a, p), (3500, Some(650)));
        // every seed loses; the only profit sits inside (1024, 2048) (head returned null). The 1% fee rounding makes
        // 1500 a one-unit spike over a 24-unit plateau: round 3 stops 128 splits after the pocket (eps = 1 unit) and
        // reports the open bound, exactly as the JS twin does.
        let neg = |x: u128| {
            let base = x - (x + 99) / 100;
            Some(if x <= 1100 || x >= 1900 { base } else { base + (x - 1100).min(1900 - x) / 10 })
        };
        let (a, p, _, gap) = lattice_search(100_000, 10, neg);
        assert!(a > 1100 && a < 1900 && p >= Some(24), "{a} {p:?}");
        assert!(gap > 0);
    }

    #[test]
    fn sizer_branch_and_bound_matches_a_dense_scan_on_small_lattices() {
        let mut r = Rng(0x9e37_79b9_7f4a_7c15);
        for trial in 0..300 {
            let cap = 2 + r.range(0, 1_500);
            let mut breaks = vec![0u128];
            while *breaks.last().unwrap() < cap + 1 {
                breaks.push(breaks.last().unwrap() + 1 + r.range(0, cap / 3 + 1));
            }
            let slopes: Vec<u128> = breaks.iter().map(|_| r.range(0, 13)).collect();
            let mut outs = vec![0u128];
            let mut seg = 0;
            for x in 1..=cap {
                while breaks[seg + 1] <= x {
                    seg += 1;
                }
                outs.push(outs.last().unwrap() + slopes[seg]);
            }
            let quote = |x: u128| Some(outs[x as usize] / 4);
            let gas = 1 + r.range(0, 20);
            let mut dense: (u128, i128) = (0, i128::MIN);
            for x in 1..=cap {
                let p = (outs[x as usize] / 4) as i128 - x as i128;
                if p > dense.1 {
                    dense = (x, p);
                }
            }
            let (a, p, _, gap) = lattice_search(cap, gas, quote);
            if dense.1 > gas as i128 {
                assert_eq!((a, p), (dense.0, Some(dense.1)), "trial {trial}");
                // eps = 1 unit and the lattice fits the budget: the queue closes and certifies exactness
                assert_eq!(gap, 0, "trial {trial}");
            } else {
                assert!(p.unwrap() <= gas as i128, "trial {trial}");
            }
        }
    }

    #[test]
    fn sizer_quote_count_stays_within_the_documented_bound() {
        // 129 seeds + 2 refines of <= 192 + W67_SEARCH_BUDGET splits (the capacity probes are size_cycle's).
        let bound = 129 + 2 * 192 + W67_SEARCH_BUDGET as usize;
        let cap = (1u128 << 120) - 1;
        let plus_one = |x: u128| Some(x + 1);
        let stairs = |x: u128| Some(x + if x % 1_000 == 0 { 5 } else { 0 });
        let smooth = |x: u128| Some(x + (x / 1_000).min(1u128 << 100) - (x / (1u128 << 60)).pow(2).min(x / 1_000));
        for (name, n) in [("plus_one", lattice_best(cap, 1, plus_one).2), ("stairs", lattice_best(cap, 1, stairs).2),
                          ("smooth", lattice_best(cap, 1, smooth).2)] {
            assert!(n <= bound, "{name}: {n} quotes > {bound}");
        }
    }

    #[test]
    fn sizer_smooth_peaks_stay_within_400_quotes_and_a_closable_bound_certifies_eps() {
        // the owner's latency fixture shape: a concave arb curve, one smooth peak, capacity far above it
        // (1.003 x K / (x + K): monotone and concave, profit peaks near 7.5e9 at K = 5e12)
        const K: u128 = 5_000_000_000_000;
        let smooth = |x: u128| mul_div_floor(x, K, x + K).and_then(|v| mul_div_floor(v, 1_003, 1_000));
        for cap in [1u128 << 41, 1u128 << 80, (1u128 << 120) - 1] {
            let (a, p, n, gap) = lattice_search(cap, 1_000, smooth);
            assert!(n <= 400, "cap {cap}: {n} quotes");
            assert!(a > 7_000_000_000 && a < 8_000_000_000 && p > Some(1_000) && gap > 0, "cap {cap}: {a} {p:?} {gap}");
            // a local optimum at one-unit resolution (the golden-section refine is exact on a unimodal profit)
            let f = |x: u128| smooth(x).unwrap() as i128 - x as i128;
            assert!(f(a) >= f(a - 1) && f(a) >= f(a + 1) && p == Some(f(a)));
        }
        // steep ramp to a flat top at 100,000 (profit 1e8, eps = 1e4): the plateau closes below eps
        let ramp = |x: u128| Some(x + 1_000 * x.min(100_000));
        let (a, p, n, gap) = lattice_search(200_000, 1_000, ramp);
        assert_eq!((a, p), (100_000, Some(100_000_000)));
        assert!(gap > 0 && gap < 10_000 && n <= 100, "gap {gap}, {n} quotes");
    }

    #[test]
    fn sizer_dominated_lenders_cost_no_quotes_and_report_the_gap() {
        let mut one = cpmm_cycle(2_000_000_000 * E6);
        let mut three = one.clone();
        three["lenders"] = json!([{"kind":"MORPHO","provider":"0x01","capacity":(2_000_000_000 * E6).to_string()},
            {"kind":"BALANCER","provider":"0x02","capacity":(50_000_000 * E6).to_string()},
            {"kind":"AAVE","provider":"0x03","capacity":(500_000_000 * E6).to_string()}]);
        one["maxBorrow"] = json!((2_000_000_000 * E6).to_string());
        three["maxBorrow"] = one["maxBorrow"].clone();
        let s = sized_of(vec![one, three]);
        assert_eq!(s[0], s[1]);
        let gap: u128 = get(&s[0], "optimalityGapRaw").parse().unwrap();
        assert!(gap > 0, "a smooth peak is not certified by a monotone-only bound");
    }

    #[test]
    fn gap_order_is_relative_and_exact_at_the_u128_extremes() {
        let gap = |mag: u128, l: u128, amt_l: u128| {
            let m = W::from_u128(mag);
            Gap { bound: Bound { neg: false, mag }, l, r: l, q: 0, amt_l, sq: m.mul(&m).unwrap() }
        };
        // bound^2 / amt: 100^2 / 1,000 = 10 beats 1,000^2 / 1,000,000 = 1 although its raw bound is smaller.
        assert!(gap(100, 5, 1_000) > gap(1_000, 9, 1_000_000));
        // Equal keys (3^2 / 9 == 1^2 / 1): the smaller l pops first.
        assert!(gap(1, 2, 1) > gap(3, 7, 9));
        assert!(gap(3, 1, 9) > gap(1, 2, 1));
        // u128::MAX^2 * u128::MAX < 2^384 fits W exactly; the comparison never panics or wraps.
        let top = gap(u128::MAX, 1, u128::MAX);
        let low = gap(u128::MAX - 1, 2, u128::MAX);
        assert!(top > low);
        assert!(gap(u128::MAX, 3, 1) > top);
        let mut heap = BinaryHeap::from(vec![low, top, gap(u128::MAX, 3, 1), gap(1, 4, u128::MAX)]);
        let order: Vec<u128> = std::iter::from_fn(|| heap.pop().map(|g| g.l)).collect();
        assert_eq!(order, vec![3, 1, 2, 4]);
    }

    #[test]
    fn contract_text_is_stable() {
        let c = contract();
        assert!(c.starts_with("w67max_kernels/4;W67_A_PRECISION=100;W67_FEE_DENOMINATOR=10000000000;"));
        assert!(c.contains(";W67_SEARCH_BUDGET=2048;W67_EPS_BPS=1;W67_STALL_SPLITS=128;"), "{c}");
        assert!(c.ends_with(";W67_MAX_BORROW_BITS=120;W67_JSON_ABI=1"));
    }
}
