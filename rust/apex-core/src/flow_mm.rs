//! apex/flow_mm.py's fill simulator and book feature, ported line for line (HL_EDGE 97; xyz_mm, HL_EDGE 102, runs the same code).
//!
//! The registered rules are the Python's, so this keeps its floats in its order (pynum.rs) and is checked against it fill by fill
//! (tests/test_core_bridge.py). What it reproduces:
//!   - `simulate`: per decision, Avellaneda-Stoikov quotes (`as_quote`), placed on the 5-figure grid inside the touch (`place`),
//!     and the fill rule (`filled`): a quote better than the touch fills on any taker trade on its side at or through it; at the
//!     touch, when trades at its price exceed the size shown at the decision (last in line) or a trade prints through it; behind the
//!     touch, only on a trade through it. One fill per side per step, at the quote, maker fee on each; flat at the end across the
//!     spread with the taker fee.
//!   - `depth_imbalance`: (bid dollars - ask dollars) / both within 1 % of the mid, per book snapshot, as of each decision.
//! The random control's coin flips come from numpy's generator in the Python bridge, so both versions see the same draws.

use crate::pynum::{mean, np_pow, pairwise_sum, py_ceil, py_div, py_floor, py_log, py_log10, py_max, py_min, py_pow, searchsorted_right, PyMathError};

/// The module constants simulate() reads (flow_mm.py), passed in so the Python's values are the ones used.
#[derive(Debug, Clone, Copy)]
pub struct FlowParams {
    pub step_ms: i64,
    pub order_usd: f64,
    pub max_units: f64,
    pub gamma: f64,
    pub kappa: f64,
    pub tau_s: f64,
    pub maker_bp: f64,
    pub taker_bp: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Variant {
    /// "as" (and any name the Python does not special-case)
    Plain,
    Gate,
    Random,
    Skew,
}

impl Variant {
    pub fn from_name(s: &str) -> Variant {
        match s {
            "gate" => Variant::Gate,
            "random" => Variant::Random,
            "skew" => Variant::Skew,
            _ => Variant::Plain,
        }
    }
}

/// One coin-day's decisions (the snapshot frame's columns) and trades (sorted by time, as the Python sorts them).
pub struct FlowInput<'a> {
    pub t: &'a [i64],
    pub mid: &'a [f64],
    pub bid: &'a [f64],
    pub ask: &'a [f64],
    pub bid_sz: &'a [f64],
    pub ask_sz: &'a [f64],
    pub sigma: &'a [f64],
    pub fwd: &'a [f64],
    pub tr_t: &'a [i64],
    pub tr_px: &'a [f64],
    pub tr_sz: &'a [f64],
    /// +1 a buyer took ("B"), -1 a seller ("A"), 0 anything else
    pub tr_side: &'a [i8],
    /// The model's predicted move per decision; None when there is no model yet.
    pub pred: Option<&'a [f64]>,
    pub threshold: f64,
    pub rnd_bid: &'a [bool],
    pub rnd_ask: &'a [bool],
}

#[derive(Debug, Clone)]
pub struct Fill {
    pub k: u32,
    pub side: i8,
    pub px: f64,
}

#[derive(Debug, Clone)]
pub struct VariantResult {
    pub name: String,
    pub pnl: f64,
    pub fees: f64,
    pub notional: f64,
    pub fills: u64,
    pub markout_30s_bp: f64,
    pub pnl_bp: f64,
    pub end_units: f64,
    pub fill_log: Vec<Fill>,
}

/// flow_mm.tick_of: Hyperliquid prices carry at most five significant figures.
pub fn tick_of(px: f64) -> Result<f64, PyMathError> {
    if px > 0.0 {
        let e = py_floor(py_log10(px)?)? - 4.0;
        py_pow(10.0, e)
    } else {
        Ok(0.0)
    }
}

/// flow_mm.as_quote, with ln(1 + gamma / kappa) computed once by the caller. sigma comes from a numpy array, so its square is
/// numpy's power: inf on overflow, which the floor in `place` then refuses, as the Python's math.floor does.
fn as_quote(mid: f64, q_units: f64, sigma_bp: f64, shift_bp: f64, p: &FlowParams, log_term: f64) -> Result<(f64, f64), PyMathError> {
    let s2 = np_pow(sigma_bp, 2.0);
    let res = -q_units * p.gamma * s2 * p.tau_s + shift_bp;
    let half = 0.5 * p.gamma * s2 * p.tau_s + (1.0 / p.gamma) * log_term;
    let r = mid * (1.0 + res * 1e-4);
    Ok((r * (1.0 - half * 1e-4), r * (1.0 + half * 1e-4)))
}

/// flow_mm.place
fn place(bid: f64, ask: f64, best_bid: f64, best_ask: f64) -> Result<(f64, f64), PyMathError> {
    let tk = tick_of((best_bid + best_ask) / 2.0)?;
    let b = py_min(py_floor(py_div(bid, tk)?)? * tk, best_ask - tk);
    let a = py_max(py_ceil(py_div(ask, tk)?)? * tk, best_bid + tk);
    Ok((b, a))
}

/// flow_mm.filled: side +1 a resting bid, -1 a resting ask; the trades are those of the step after the decision.
pub fn filled(side: i8, px: f64, best: f64, shown: f64, tr_px: &[f64], tr_sz: &[f64], tr_side: &[i8], scratch: &mut Vec<f64>) -> Result<bool, PyMathError> {
    if tr_px.is_empty() {
        return Ok(false);
    }
    let taker: i8 = if side > 0 { -1 } else { 1 }; // sellers reach a bid, buyers an ask
    let eps = tick_of(px)? / 2.0;
    let through = (0..tr_px.len()).any(|i| tr_side[i] == taker && if side > 0 { tr_px[i] < px - eps } else { tr_px[i] > px + eps });
    if through {
        return Ok(true);
    }
    let at = |i: usize| tr_side[i] == taker && (tr_px[i] - px).abs() < eps;
    let better = if side > 0 { px > best + eps } else { px < best - eps };
    if better {
        return Ok((0..tr_px.len()).any(at));
    }
    if (px - best).abs() < eps {
        scratch.clear();
        scratch.extend((0..tr_px.len()).filter(|&i| at(i)).map(|i| tr_sz[i]));
        return Ok(pairwise_sum(scratch) > shown);
    }
    Ok(false)
}

/// flow_mm.simulate for the given variants, in their order, skipping gate/random/skew when there is no model (as the Python does).
pub fn simulate(inp: &FlowInput, p: &FlowParams, variants: &[String]) -> Result<Vec<VariantResult>, PyMathError> {
    let n = inp.t.len();
    if n == 0 {
        return Err(PyMathError); // the Python indexes M[0] and raises
    }
    let lo: Vec<usize> = inp.t.iter().map(|&t| searchsorted_right(inp.tr_t, t)).collect();
    let hi: Vec<usize> = inp.t.iter().map(|&t| searchsorted_right(inp.tr_t, t + p.step_ms)).collect();
    let zeros = vec![0.0; n];
    let pv: &[f64] = inp.pred.unwrap_or(&zeros);
    let log_term = py_log(1.0 + p.gamma / p.kappa)?;
    let mut scratch = Vec::with_capacity(64);
    let mut out = Vec::new();
    for name in variants {
        let v = Variant::from_name(name);
        if v != Variant::Plain && inp.pred.is_none() {
            continue;
        }
        let (mut inv, mut cash, mut fees, mut notional) = (0.0f64, 0.0f64, 0.0f64, 0.0f64);
        let mut n_fill = 0u64;
        let mut marks: Vec<f64> = Vec::new();
        let mut log = Vec::new();
        let units = inp.order_usd_units(p);
        for k in 0..n {
            let m = inp.mid[k];
            let q_units = inv / units;
            let (bid, ask) = as_quote(m, q_units, inp.sigma[k], if v == Variant::Skew { pv[k] } else { 0.0 }, p, log_term)?;
            let (bid, ask) = place(bid, ask, inp.bid[k], inp.ask[k])?;
            let mut want_bid = q_units < p.max_units;
            let mut want_ask = q_units > -p.max_units;
            match v {
                Variant::Gate => {
                    want_bid &= !(pv[k] < -inp.threshold);
                    want_ask &= !(pv[k] > inp.threshold);
                }
                Variant::Random => {
                    want_bid &= !inp.rnd_bid[k];
                    want_ask &= !inp.rnd_ask[k];
                }
                _ => {}
            }
            let (a, b) = (lo[k], hi[k].max(lo[k]));
            let (spx, ssz, ssd) = (&inp.tr_px[a..b], &inp.tr_sz[a..b], &inp.tr_side[a..b]);
            for (side, px, best, shown, want) in [(1i8, bid, inp.bid[k], inp.bid_sz[k], want_bid), (-1i8, ask, inp.ask[k], inp.ask_sz[k], want_ask)] {
                if want && filled(side, px, best, shown, spx, ssz, ssd, &mut scratch)? {
                    let s = side as f64;
                    inv += s * units;
                    cash -= s * units * px;
                    let fee = units * px * p.maker_bp * 1e-4;
                    fees += fee;
                    cash -= fee;
                    notional += units * px;
                    n_fill += 1;
                    marks.push(s * (m * (1.0 + inp.fwd[k] * 1e-4) / px - 1.0) * 1e4); // the fill against the mid 30 s after the decision
                    log.push(Fill { k: k as u32, side, px });
                }
            }
        }
        let last = n - 1;
        let exit_px = if inv < 0.0 { inp.ask[last] } else { inp.bid[last] };
        let exit_fee = inv.abs() * exit_px * p.taker_bp * 1e-4;
        cash += inv * exit_px - exit_fee;
        out.push(VariantResult {
            name: name.clone(),
            pnl: cash,
            fees: fees + exit_fee,
            notional,
            fills: n_fill,
            markout_30s_bp: if marks.is_empty() { f64::NAN } else { mean(&marks) },
            pnl_bp: if notional != 0.0 { cash / notional * 1e4 } else { f64::NAN },
            end_units: inv / units,
            fill_log: log,
        });
    }
    Ok(out)
}

impl FlowInput<'_> {
    /// `units = ORDER_USD / M[0]`
    fn order_usd_units(&self, p: &FlowParams) -> f64 {
        p.order_usd / self.mid[0]
    }
}

/// flow_mm._depth_imbalance. Book rows in the frame's order (time, side +1 "B" / -1 "A" / 0 other, px, sz); decisions `ts`.
/// Groups by time in ascending order, keeping row order inside a group, as pandas groupby does.
pub fn depth_imbalance(b_t: &[i64], b_side: &[i8], b_px: &[f64], b_sz: &[f64], ts: &[i64], max_age_ms: i64) -> Vec<f64> {
    let n = b_t.len();
    if n == 0 {
        return vec![0.0; ts.len()];
    }
    let mut order: Vec<usize> = (0..n).collect();
    order.sort_by_key(|&i| b_t[i]); // stable: keeps row order within a time
    let mut rows: Vec<(i64, f64)> = Vec::new();
    let (mut bx, mut ax) = (Vec::new(), Vec::new());
    let mut i = 0;
    while i < n {
        let t = b_t[order[i]];
        let mut j = i;
        while j < n && b_t[order[j]] == t {
            j += 1;
        }
        let g = &order[i..j];
        let nb = g.iter().filter(|&&r| b_side[r] == 1).count();
        let na = g.iter().filter(|&&r| b_side[r] == -1).count();
        if nb > 0 && na > 0 {
            // pandas max/min skip NaN; all-NaN gives NaN
            let bmax = g.iter().filter(|&&r| b_side[r] == 1).map(|&r| b_px[r]).filter(|x| !x.is_nan()).fold(None, |acc: Option<f64>, x| Some(acc.map_or(x, |a| if x > a { x } else { a })));
            let amin = g.iter().filter(|&&r| b_side[r] == -1).map(|&r| b_px[r]).filter(|x| !x.is_nan()).fold(None, |acc: Option<f64>, x| Some(acc.map_or(x, |a| if x < a { x } else { a })));
            let m = (bmax.unwrap_or(f64::NAN) + amin.unwrap_or(f64::NAN)) / 2.0;
            let (lo_b, hi_a) = (m * 0.99, m * 1.01);
            bx.clear();
            ax.clear();
            for &r in g {
                let v = b_px[r] * b_sz[r];
                let v = if v.is_nan() { 0.0 } else { v }; // nansum fills NaN with 0
                if b_side[r] == 1 && b_px[r] >= lo_b {
                    bx.push(v);
                } else if b_side[r] == -1 && b_px[r] <= hi_a {
                    ax.push(v);
                }
            }
            let bu = pairwise_sum(&bx);
            let au = pairwise_sum(&ax);
            rows.push((t, if bu + au > 0.0 { (bu - au) / (bu + au) } else { 0.0 }));
        }
        i = j;
    }
    if rows.is_empty() {
        return vec![0.0; ts.len()];
    }
    let bt: Vec<i64> = rows.iter().map(|r| r.0).collect();
    ts.iter()
        .map(|&t| {
            let j = searchsorted_right(&bt, t) as i64 - 1;
            let c = j.max(0) as usize;
            if j >= 0 && t - bt[c] <= max_age_ms {
                rows[c].1
            } else {
                0.0
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn params() -> FlowParams {
        FlowParams { step_ms: 5000, order_usd: 1000.0, max_units: 5.0, gamma: 0.1, kappa: 1.5, tau_s: 60.0, maker_bp: 1.5, taker_bp: 4.5 }
    }

    #[test]
    fn tick_and_fill_rules() {
        assert_eq!(tick_of(97123.0).unwrap(), py_pow(10.0, 0.0).unwrap());
        assert_eq!(tick_of(0.0).unwrap(), 0.0);
        let mut s = Vec::new();
        // a bid at the touch, 5 shown: 3 + 3 at our price from sellers fills; buyers never do
        assert!(filled(1, 100.0, 100.0, 5.0, &[100.0, 100.0], &[3.0, 3.0], &[-1, -1], &mut s).unwrap());
        assert!(!filled(1, 100.0, 100.0, 5.0, &[100.0, 100.0], &[3.0, 3.0], &[1, 1], &mut s).unwrap());
        assert!(!filled(1, 100.0, 100.0, 5.0, &[100.0], &[3.0], &[-1], &mut s).unwrap());
        // through the bid always fills; behind the touch only through
        assert!(filled(1, 99.0, 100.0, 5.0, &[98.0], &[0.1], &[-1], &mut s).unwrap());
        assert!(!filled(1, 99.0, 100.0, 5.0, &[99.0], &[9.0], &[-1], &mut s).unwrap());
        // better than the touch: any trade at it
        assert!(filled(-1, 100.5, 101.0, 5.0, &[100.5], &[0.01], &[1], &mut s).unwrap());
    }

    #[test]
    fn simulate_runs_and_flattens() {
        let t: Vec<i64> = (0..4).map(|i| 1_000_000 + i * 5000).collect();
        let mid = vec![100.0; 4];
        let bid = vec![99.99; 4];
        let ask = vec![100.01; 4];
        let sz = vec![1.0; 4];
        let sig = vec![1.0; 4];
        let fwd = vec![0.0; 4];
        let tr_t = vec![1_000_001, 1_005_001];
        let tr_px = vec![99.0, 101.0];
        let tr_sz = vec![1.0, 1.0];
        let tr_side = vec![-1i8, 1];
        let rb = vec![false; 4];
        let inp = FlowInput { t: &t, mid: &mid, bid: &bid, ask: &ask, bid_sz: &sz, ask_sz: &sz, sigma: &sig, fwd: &fwd, tr_t: &tr_t, tr_px: &tr_px, tr_sz: &tr_sz, tr_side: &tr_side, pred: None, threshold: 0.0, rnd_bid: &rb, rnd_ask: &rb };
        let r = simulate(&inp, &params(), &["as".into(), "gate".into()]).unwrap();
        assert_eq!(r.len(), 1);
        assert_eq!(r[0].fills, 2);
        assert!(r[0].end_units.abs() < 1e-12);
    }

    #[test]
    fn depth_feature() {
        let t = [10, 10, 10, 20, 20];
        let side = [1i8, 1, -1, 1, 0];
        let px = [100.0, 50.0, 101.0, 100.0, 1.0];
        let sz = [1.0, 1.0, 1.0, 1.0, 1.0];
        let v = depth_imbalance(&t, &side, &px, &sz, &[5, 10, 15, 100], 60);
        assert_eq!(v[0], 0.0);
        assert_eq!(v[1], (100.0 - 101.0) / (100.0 + 101.0));
        assert_eq!(v[2], v[1]);
        assert_eq!(v[3], 0.0);
    }
}
