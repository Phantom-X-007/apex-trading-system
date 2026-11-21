//! Fixed-point prices and quantities: i64 scaled by 10^8, and an exact decimal used to round to them.
//!
//! Why fixed point: a float cannot hold 0.1, so two prices that print the same can compare unequal, and a sum of fills can drift
//! from the order's size. Every price and size Hyperliquid accepts has at most 8 decimals (spot MAX_DECIMALS is 8), so an i64 at
//! 10^8 holds all of them exactly, up to about 92 billion. Products (notional) are taken in i128.

use std::fmt;

/// Units per whole: 10^8.
pub const SCALE: i64 = 100_000_000;
/// Decimal places the fixed types carry.
pub const DECIMALS: i32 = 8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FixedError {
    Empty,
    Syntax(String),
    /// More decimals than 10^-8 can hold, when exactness was asked for.
    TooPrecise(String),
    OutOfRange(String),
    NotFinite,
    NotPositive,
}

impl fmt::Display for FixedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FixedError::Empty => write!(f, "empty number"),
            FixedError::Syntax(s) => write!(f, "not a number: {s:?}"),
            FixedError::TooPrecise(s) => write!(f, "more than 8 decimals: {s:?}"),
            FixedError::OutOfRange(s) => write!(f, "out of range: {s:?}"),
            FixedError::NotFinite => write!(f, "not a finite number"),
            FixedError::NotPositive => write!(f, "must be positive"),
        }
    }
}

impl std::error::Error for FixedError {}

fn pow10(k: u32) -> i128 {
    10i128.pow(k)
}

fn digits(mut m: i128) -> u32 {
    m = m.abs();
    let mut n = 1;
    while m >= 10 {
        m /= 10;
        n += 1;
    }
    n
}

/// An exact decimal, `mant * 10^exp`. Parsed from text or from a float's shortest round-trip digits, which are the digits
/// Python's `str(float)` prints, so it sees what ccxt's `Decimal(str(x))` sees.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Dec {
    pub mant: i128,
    pub exp: i32,
}

impl Dec {
    pub const ZERO: Dec = Dec { mant: 0, exp: 0 };

    pub fn new(mant: i128, exp: i32) -> Dec {
        Dec { mant, exp }
    }

    /// Plain or scientific decimal text: "97123.5", "-0.001", "1e-05", "1.5E3".
    pub fn parse(s: &str) -> Result<Dec, FixedError> {
        let t = s.trim();
        if t.is_empty() {
            return Err(FixedError::Empty);
        }
        let bad = || FixedError::Syntax(t.to_string());
        let (body, e10) = match t.find(['e', 'E']) {
            Some(i) => (&t[..i], t[i + 1..].parse::<i32>().map_err(|_| bad())?),
            None => (t, 0),
        };
        let (neg, body) = match body.as_bytes().first() {
            Some(b'-') => (true, &body[1..]),
            Some(b'+') => (false, &body[1..]),
            _ => (false, body),
        };
        let (int, frac) = match body.find('.') {
            Some(i) => (&body[..i], &body[i + 1..]),
            None => (body, ""),
        };
        if int.is_empty() && frac.is_empty() {
            return Err(bad());
        }
        let mut mant: i128 = 0;
        let mut sig = 0u32;
        for c in int.bytes().chain(frac.bytes()) {
            if !c.is_ascii_digit() {
                return Err(bad());
            }
            if mant != 0 || c != b'0' {
                sig += 1;
            }
            if sig > 36 {
                return Err(FixedError::OutOfRange(t.to_string()));
            }
            mant = mant * 10 + (c - b'0') as i128;
        }
        let exp = e10.checked_sub(frac.len() as i32).ok_or_else(|| FixedError::OutOfRange(t.to_string()))?;
        if !(-400..=400).contains(&exp) {
            return Err(FixedError::OutOfRange(t.to_string()));
        }
        Ok(Dec { mant: if neg { -mant } else { mant }, exp })
    }

    /// The float's shortest round-trip digits, as Python's `repr` picks them: the fewest significant digits that read back as the
    /// same float, correctly rounded from the exact binary value with ties to even. (Rust's own shortest form can break such a
    /// tie the other way, 95468267917.70313 against Python's ...70312, which would move a rounding at that digit.)
    pub fn from_f64(x: f64) -> Result<Dec, FixedError> {
        if !x.is_finite() {
            return Err(FixedError::NotFinite);
        }
        for p in 0..17usize {
            let s = format!("{x:.p$e}");
            if s.parse::<f64>().ok() == Some(x) {
                return Dec::parse(&s);
            }
        }
        Dec::parse(&format!("{x:.16e}"))
    }

    pub fn is_zero(&self) -> bool {
        self.mant == 0
    }

    pub fn is_negative(&self) -> bool {
        self.mant < 0
    }

    /// Position of the leading digit, as Python's `Decimal.adjusted()`: 123.4 -> 2, 0.0012 -> -3.
    pub fn adjusted(&self) -> i32 {
        if self.mant == 0 {
            return self.exp;
        }
        digits(self.mant) as i32 - 1 + self.exp
    }

    /// Round to `d` decimal places, halves away from zero (Python's ROUND_HALF_UP, which ccxt sets). `d` may be negative (tens).
    pub fn round_places(self, d: i32) -> Dec {
        if self.exp >= -d {
            return self;
        }
        let k = (-d - self.exp) as u32;
        if k > 38 {
            return Dec { mant: 0, exp: -d };
        }
        let p = pow10(k);
        let mut q = self.mant / p;
        let r = (self.mant % p).abs();
        if r * 2 >= p {
            q += self.mant.signum();
        }
        Dec { mant: q, exp: -d }
    }

    /// Cut to `d` decimal places toward zero: the result is never larger in size than the input.
    pub fn trunc_places(self, d: i32) -> Dec {
        if self.exp >= -d {
            return self;
        }
        let k = (-d - self.exp) as u32;
        if k > 38 {
            return Dec { mant: 0, exp: -d };
        }
        Dec { mant: self.mant / pow10(k), exp: -d }
    }

    /// Drop trailing zeros (same value).
    pub fn normalized(self) -> Dec {
        if self.mant == 0 {
            return Dec::ZERO;
        }
        let (mut m, mut e) = (self.mant, self.exp);
        while m % 10 == 0 {
            m /= 10;
            e += 1;
        }
        Dec { mant: m, exp: e }
    }

    /// Decimal places after normalising (0 for integers).
    pub fn decimals(self) -> i32 {
        let n = self.normalized();
        (-n.exp).max(0)
    }

    /// Significant digits after normalising.
    pub fn sig_figs(self) -> u32 {
        let n = self.normalized();
        if n.mant == 0 {
            0
        } else {
            digits(n.mant)
        }
    }

    pub fn cmp_value(self, other: Dec) -> std::cmp::Ordering {
        let e = self.exp.min(other.exp);
        let a = self.mant * pow10((self.exp - e) as u32);
        let b = other.mant * pow10((other.exp - e) as u32);
        a.cmp(&b)
    }

    /// Exactly as units of 10^-8, or an error if it has more decimals or does not fit an i64.
    pub fn to_units(self) -> Result<i64, FixedError> {
        let shift = self.exp + DECIMALS;
        let v = if shift >= 0 {
            if shift > 30 {
                return Err(FixedError::OutOfRange(self.to_string()));
            }
            self.mant.checked_mul(pow10(shift as u32)).ok_or_else(|| FixedError::OutOfRange(self.to_string()))?
        } else {
            let k = (-shift) as u32;
            if k > 38 {
                return if self.mant == 0 { Ok(0) } else { Err(FixedError::TooPrecise(self.to_string())) };
            }
            let p = pow10(k);
            if self.mant % p != 0 {
                return Err(FixedError::TooPrecise(self.to_string()));
            }
            self.mant / p
        };
        i64::try_from(v).map_err(|_| FixedError::OutOfRange(self.to_string()))
    }

    pub fn from_units(units: i64) -> Dec {
        Dec { mant: units as i128, exp: -DECIMALS }.normalized()
    }

    /// The nearest float (Rust's parser rounds correctly, as Python's `float(str)` does).
    pub fn to_f64(self) -> f64 {
        format!("{}e{}", self.mant, self.exp).parse::<f64>().unwrap_or(f64::NAN)
    }
}

impl fmt::Display for Dec {
    /// Plain notation without trailing zeros: "97123.5", "0.00001", "120".
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let n = self.normalized();
        let neg = n.mant < 0;
        let m = n.mant.abs().to_string();
        let s = if n.exp >= 0 {
            format!("{}{}", m, "0".repeat(n.exp as usize))
        } else {
            let k = (-n.exp) as usize;
            if m.len() > k {
                format!("{}.{}", &m[..m.len() - k], &m[m.len() - k..])
            } else {
                format!("0.{}{}", "0".repeat(k - m.len()), m)
            }
        };
        write!(f, "{}{}", if neg { "-" } else { "" }, s)
    }
}

macro_rules! fixed_type {
    ($name:ident, $what:literal) => {
        #[doc = concat!("A ", $what, " in units of 10^-8 (i64).")]
        #[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default)]
        pub struct $name(pub i64);

        impl $name {
            pub const ZERO: $name = $name(0);

            /// Exact: text with more than 8 decimals is an error, never rounded silently.
            pub fn parse(s: &str) -> Result<$name, FixedError> {
                Ok($name(Dec::parse(s)?.to_units()?))
            }

            pub fn from_dec(d: Dec) -> Result<$name, FixedError> {
                Ok($name(d.to_units()?))
            }

            pub fn units(self) -> i64 {
                self.0
            }

            pub fn dec(self) -> Dec {
                Dec::from_units(self.0)
            }

            /// For reports and the Python side only: never used to decide anything.
            pub fn to_f64(self) -> f64 {
                self.dec().to_f64()
            }
        }

        impl fmt::Display for $name {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                write!(f, "{}", self.dec())
            }
        }
    };
}

fixed_type!(Price, "price");
fixed_type!(Qty, "quantity");

/// price * qty in units of 10^-8 of the quote, exact when the product has at most 8 decimals, otherwise rounded down.
pub fn notional_units(px: Price, sz: Qty) -> i128 {
    (px.0 as i128 * sz.0 as i128).div_euclid(SCALE as i128)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_and_print() {
        assert_eq!(Price::parse("97123.5").unwrap().0, 9_712_350_000_000);
        assert_eq!(Price::parse("0.00000001").unwrap().0, 1);
        assert_eq!(Price::parse("1e-05").unwrap().0, 1000);
        assert!(matches!(Price::parse("0.000000001"), Err(FixedError::TooPrecise(_))));
        assert_eq!(Price::parse("120").unwrap().to_string(), "120");
        assert_eq!(Qty::parse("-0.25").unwrap().to_string(), "-0.25");
        assert!(Price::parse("abc").is_err());
        assert!(Price::parse("").is_err());
        assert!(Price::parse("1.2.3").is_err());
    }

    #[test]
    fn rounding_modes() {
        let d = Dec::parse("2.345").unwrap();
        assert_eq!(d.round_places(2).to_string(), "2.35");
        assert_eq!(Dec::parse("-2.345").unwrap().round_places(2).to_string(), "-2.35");
        assert_eq!(d.trunc_places(2).to_string(), "2.34");
        assert_eq!(Dec::parse("1250").unwrap().round_places(-2).to_string(), "1300");
        assert_eq!(Dec::parse("0.0012").unwrap().adjusted(), -3);
        assert_eq!(Dec::parse("123.4").unwrap().adjusted(), 2);
    }

    #[test]
    fn shortest_digits() {
        assert_eq!(Dec::from_f64(0.1).unwrap().to_string(), "0.1");
        assert_eq!(Dec::from_f64(1e-5).unwrap().to_string(), "0.00001");
        assert_eq!(Dec::from_f64(123456.789).unwrap().to_f64(), 123456.789);
        assert!(Dec::from_f64(f64::NAN).is_err());
    }
}
