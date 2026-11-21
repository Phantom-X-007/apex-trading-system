//! Python and numpy arithmetic, reproduced bit for bit, so the ported research kernels give the same floats as the Python ones.
//!
//! The fill models in apex/flow_mm.py and apex/maker_exec.py are registered research (HL_EDGE 97, 102, 251): their verdicts must
//! not move because the engine changed. They compute in floats, so the port keeps their floats, in their order:
//!   - numpy's `sum` adds in pairwise blocks of 8 (not left to right), and `mean` is that sum over n;
//!   - `math.log`, `math.log10` and `**` call the C library. The calls here go to the same functions (black_box stops the compiler
//!     folding or rewriting them, e.g. `pow(x, 2.0)` into `x * x`), and inside the Python process they resolve to the same libm;
//!   - `round(x, 10)` rounds the exact binary value half to even, as Rust's fixed formatting does;
//!   - `min(a, b)` keeps `a` unless `b < a`, `max(a, b)` keeps `a` unless `b > a` (NaN-sensitive, unlike f64::min).
//! A Python exception (floor of a NaN, division by zero) becomes `Err(PyMathError)`; the bridge then runs the Python code, which
//! raises as before.

use std::hint::black_box;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PyMathError;

/// numpy's pairwise summation of a contiguous float64 array (numpy/_core/src/umath/loops_utils.h.src, PW_BLOCKSIZE 128).
pub fn pairwise_sum(a: &[f64]) -> f64 {
    let n = a.len();
    if n < 8 {
        let mut res = 0.0;
        for &x in a {
            res += x;
        }
        res
    } else if n <= 128 {
        let mut r = [a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7]];
        let mut i = 8;
        while i < n - (n % 8) {
            for j in 0..8 {
                r[j] += a[i + j];
            }
            i += 8;
        }
        let mut res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
        while i < n {
            res += a[i];
            i += 1;
        }
        res
    } else {
        let mut n2 = n / 2;
        n2 -= n2 % 8;
        pairwise_sum(&a[..n2]) + pairwise_sum(&a[n2..])
    }
}

/// `float(np.mean(list))`; NaN for an empty list (callers guard it, as the Python does).
pub fn mean(a: &[f64]) -> f64 {
    pairwise_sum(a) / a.len() as f64
}

/// `np.searchsorted(a, v, side="right")` on a sorted array.
pub fn searchsorted_right<T: PartialOrd + Copy>(a: &[T], v: T) -> usize {
    a.partition_point(|x| *x <= v)
}

/// `np.searchsorted(a, v, side="left")`.
pub fn searchsorted_left<T: PartialOrd + Copy>(a: &[T], v: T) -> usize {
    a.partition_point(|x| *x < v)
}

/// Python's `min(a, b)` on floats.
pub fn py_min(a: f64, b: f64) -> f64 {
    if b < a {
        b
    } else {
        a
    }
}

/// Python's `max(a, b)` on floats.
pub fn py_max(a: f64, b: f64) -> f64 {
    if b > a {
        b
    } else {
        a
    }
}

/// `math.floor(x)` as a float; Python raises on NaN and infinity.
pub fn py_floor(x: f64) -> Result<f64, PyMathError> {
    if x.is_finite() {
        Ok(x.floor())
    } else {
        Err(PyMathError)
    }
}

pub fn py_ceil(x: f64) -> Result<f64, PyMathError> {
    if x.is_finite() {
        Ok(x.ceil())
    } else {
        Err(PyMathError)
    }
}

/// `a / b`: Python raises ZeroDivisionError on a zero divisor.
pub fn py_div(a: f64, b: f64) -> Result<f64, PyMathError> {
    if b == 0.0 {
        Err(PyMathError)
    } else {
        Ok(a / b)
    }
}

/// `math.log(x)` (C `log`). Python raises for x <= 0.
pub fn py_log(x: f64) -> Result<f64, PyMathError> {
    if x > 0.0 && !x.is_nan() {
        Ok(black_box(x).ln())
    } else if x.is_nan() {
        Ok(x)
    } else {
        Err(PyMathError)
    }
}

/// `math.log10(x)` (C `log10`).
pub fn py_log10(x: f64) -> Result<f64, PyMathError> {
    if x > 0.0 && !x.is_nan() {
        Ok(black_box(x).log10())
    } else if x.is_nan() {
        Ok(x)
    } else {
        Err(PyMathError)
    }
}

/// `x ** y` for a float x and an integer-valued y, as CPython's float_pow does it: the C `pow`, after its special cases.
/// An infinite result from finite inputs is Python's OverflowError.
pub fn py_pow(x: f64, y: f64) -> Result<f64, PyMathError> {
    if y == 0.0 {
        return Ok(1.0);
    }
    if x.is_nan() {
        return Ok(x);
    }
    let (base, negate) = if x < 0.0 && y == y.floor() { (-x, (y % 2.0).abs() == 1.0) } else { (x, false) };
    if base == 1.0 {
        return Ok(if negate { -1.0 } else { 1.0 });
    }
    let r = black_box(base).powf(black_box(y));
    if r.is_infinite() && x.is_finite() && y.is_finite() {
        return Err(PyMathError);
    }
    Ok(if negate { -r } else { r })
}

/// numpy's scalar `x ** y` on float64 (npy_pow, the C `pow`): unlike Python's float, an overflow is inf with a warning, not an error.
pub fn np_pow(x: f64, y: f64) -> f64 {
    black_box(x).powf(black_box(y))
}

/// Python's `round(x, nd)` on a float: the exact binary value, half to even, read back.
pub fn py_round(x: f64, nd: usize) -> f64 {
    if !x.is_finite() {
        return x;
    }
    format!("{x:.nd$}").parse::<f64>().unwrap_or(x)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pairwise_matches_definition_on_small_sizes() {
        let a: Vec<f64> = (0..300).map(|i| (i as f64) * 0.1 + 1e-3).collect();
        for n in [0usize, 1, 7, 8, 9, 15, 16, 127, 128, 129, 300] {
            let s = pairwise_sum(&a[..n]);
            let exact: f64 = a[..n].iter().sum();
            assert!((s - exact).abs() <= 1e-9 * exact.abs().max(1.0), "n={n}");
        }
    }

    #[test]
    fn python_rounding() {
        assert_eq!(py_round(1.0 / 2048.0, 10), 0.0004882812);
        assert_eq!(py_round(3.0 / 2048.0, 10), 0.0014648438);
        assert!(py_round(-1e-12, 10).is_sign_negative());
        assert_eq!(py_min(1.0, f64::NAN), 1.0);
        assert!(py_min(f64::NAN, 1.0).is_nan());
        assert_eq!(searchsorted_right(&[1, 2, 2, 3], 2), 3);
        assert_eq!(searchsorted_left(&[1, 2, 2, 3], 2), 1);
        assert!(py_floor(f64::NAN).is_err());
        assert_eq!(py_pow(10.0, -4.0).unwrap(), black_box(10.0f64).powf(black_box(-4.0)));
        assert_eq!(py_pow(-3.0, 2.0).unwrap(), 9.0);
        assert!(py_pow(1e200, 2.0).is_err());
    }
}
