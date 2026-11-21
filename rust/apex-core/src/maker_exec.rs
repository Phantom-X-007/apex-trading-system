//! apex/maker_exec.py's queue-position fill model (policies A to D, registered before any result), ported line for line.
//!
//! Rules kept exactly, in the Python's floats (pynum.rs): a quote at an existing level joins the back of the displayed queue; the
//! queue ahead shrinks only by trades at that price from the side that hits us; a re-quote that keeps the price keeps the place,
//! one that moves resets to the back; a quote inside the spread has no queue; volume printed through our price counts only up to
//! its own size; same-side volume never fills; what is left at the deadline is crossed by walking the recorded book.
//! The result is the list of fill parts, which the bridge hands to maker_exec._row, so the report is the Python's own.
//!
//! One more thing is copied: which part values are numpy scalars in the Python. _row adds the parts with Python's `sum()`, which
//! since 3.12 compensates the rounding of exact floats but adds numpy float64 values plainly, so the same numbers summed as the
//! other type differ in the last digits (2026-11-21: a 900-lot order's cost_bp moved at the 13th figure). A size taken from a
//! trade or a book level is numpy; the order's own size and a re-quoted price are Python floats.

use crate::pynum::{py_round, searchsorted_left, searchsorted_right};

#[derive(Debug, Clone, Copy)]
pub struct Policy {
    pub taker: bool,
    pub cross_ms: i64,
    pub inside: bool,
}

#[derive(Debug, Clone, Copy)]
pub struct MakerParams {
    pub requote_ms: i64,
    pub max_bbo_age_ms: i64,
    pub book_max_age_ms: i64,
    pub maker_bp: f64,
    pub taker_bp: f64,
}

/// One coin's tape window, as maker_exec.Market holds it after __post_init__ (bbo sorted by time, trades stably sorted, book
/// sorted by time, side, level).
pub struct MarketView<'a> {
    pub bt: &'a [i64],
    pub bid: &'a [f64],
    pub ask: &'a [f64],
    pub bid_sz: &'a [f64],
    pub ask_sz: &'a [f64],
    pub tt: &'a [i64],
    pub tpx: &'a [f64],
    pub tsz: &'a [f64],
    /// +1 "B", -1 "A", 0 other
    pub tside: &'a [i8],
    pub kt: &'a [i64],
    pub kside: &'a [i8],
    pub kpx: &'a [f64],
    pub ksz: &'a [f64],
    pub tick: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MakerResult {
    /// (qty, px, fee bp)
    pub parts: Vec<(f64, f64, f64)>,
    /// per part: (qty is a numpy float64 in the Python, px is)
    pub numpy: Vec<(bool, bool)>,
    pub t_fill: Option<i64>,
    pub passive_qty: f64,
    pub crossed: bool,
    pub mid0: f64,
}

impl MarketView<'_> {
    /// Market.quote: index of the newest bbo no older than max_bbo_age_ms, if it is a sane two-sided quote.
    fn quote(&self, t: i64, p: &MakerParams) -> Option<usize> {
        let i = searchsorted_right(self.bt, t) as i64 - 1;
        if i < 0 || t - self.bt[i as usize] > p.max_bbo_age_ms {
            return None;
        }
        let i = i as usize;
        if self.bid[i] > 0.0 && self.ask[i] > self.bid[i] {
            Some(i)
        } else {
            None
        }
    }

    /// Market.levels: the side a taker of `side` eats, from the newest snapshot no older than book_max_age_ms.
    fn levels(&self, t: i64, side: i8, p: &MakerParams) -> Option<Vec<(f64, f64)>> {
        if self.kt.is_empty() {
            return None;
        }
        // the newest snapshot time <= t, as searchsorted on np.unique(book.time); the rows are sorted by time
        let i = searchsorted_right(self.kt, t) as i64 - 1;
        if i < 0 || t - self.kt[i as usize] > p.book_max_age_ms {
            return None;
        }
        let ts = self.kt[i as usize];
        let (a, b) = (searchsorted_left(self.kt, ts), i as usize + 1);
        let want: i8 = if side > 0 { -1 } else { 1 };
        let lv: Vec<(f64, f64)> = (a..b).filter(|&r| self.kside[r] == want).map(|r| (self.kpx[r], self.ksz[r])).collect();
        if lv.is_empty() {
            None
        } else {
            Some(lv)
        }
    }
}

/// maker_exec.walk. Its price is a numpy float64 whenever there were levels (they come from the book frame).
pub fn walk(levels: Option<&[(f64, f64)]>, top_px: f64, qty: f64) -> (f64, bool) {
    let Some(levels) = levels.filter(|l| !l.is_empty()) else { return (top_px, false) };
    let (mut left, mut cost) = (qty, 0.0f64);
    for &(px, sz) in levels {
        let take = if sz < left { sz } else { left };
        cost += take * px;
        left -= take;
        if left <= 1e-12 {
            return (cost / qty, true);
        }
    }
    cost += left * levels[levels.len() - 1].0;
    (cost / qty, false)
}

/// (price, whether the Python's price is a numpy float64)
fn taker(m: &MarketView, t: i64, side: i8, qty: f64, p: &MakerParams) -> Option<(f64, bool)> {
    let q = m.quote(t, p)?;
    let top = if side > 0 { m.ask[q] } else { m.bid[q] };
    let lv = m.levels(t, side, p);
    let np = lv.is_some();
    Some((walk(lv.as_deref(), top, qty).0, np))
}

/// maker_exec.simulate without the report row: None when the tape has no fresh quote at the decision or at the deadline.
pub fn simulate(m: &MarketView, t0: i64, side: i8, qty: f64, pol: Policy, p: &MakerParams) -> Option<MakerResult> {
    let q0 = m.quote(t0, p)?;
    if qty <= 0.0 {
        return None;
    }
    let mid0 = (m.bid[q0] + m.ask[q0]) / 2.0;
    if pol.taker {
        let (px, np) = taker(m, t0, side, qty, p)?;
        return Some(MakerResult { parts: vec![(qty, px, p.taker_bp)], numpy: vec![(false, np)], t_fill: Some(t0), passive_qty: 0.0, crossed: true, mid0 });
    }
    let deadline = t0 + pol.cross_ms;
    let mut left = qty;
    let mut left_np = false; // the order's own size is a Python float until a numpy size is taken from it
    let mut parts = Vec::new();
    let mut numpy = Vec::new();
    let (mut t, mut px, mut queue, mut last_fill): (i64, Option<f64>, f64, Option<i64>) = (t0, None, 0.0, None);
    let hit_side: i8 = if side > 0 { -1 } else { 1 }; // a seller crossing is what reaches a resting bid
    while t < deadline && left > 1e-12 {
        if let Some(q) = m.quote(t, p) {
            let (bid, ask) = (m.bid[q], m.ask[q]);
            let inside = pol.inside && m.tick > 0.0 && (ask - bid) > 2.0 * m.tick + 1e-12;
            let want = if inside {
                if side > 0 { bid + m.tick } else { ask - m.tick }
            } else if side > 0 {
                bid
            } else {
                ask
            };
            let want = py_round(want, 10);
            if px.map_or(true, |x| want != x) {
                px = Some(want);
                queue = if inside { 0.0 } else if side > 0 { m.bid_sz[q] } else { m.ask_sz[q] };
            }
        }
        let seg_end = (t + p.requote_ms).min(deadline);
        if let Some(px) = px {
            let a = searchsorted_right(m.tt, t);
            let b = searchsorted_right(m.tt, seg_end).max(a);
            let s = side as f64;
            for r in a..b {
                if m.tside[r] != hit_side {
                    continue;
                }
                let (tt, tpx, tsz) = (m.tt[r], m.tpx[r], m.tsz[r]);
                if s * (tpx - px) > 1e-12 {
                    continue; // printed on the far side of our price: never reaches us
                }
                let mut vol = tsz;
                if (tpx - px).abs() <= 1e-12 {
                    let eat = if vol < queue { vol } else { queue }; // at our price: the queue ahead goes first
                    queue -= eat;
                    vol -= eat;
                }
                if vol <= 0.0 {
                    continue;
                }
                let (take, take_np) = if vol < left { (vol, true) } else { (left, left_np) };
                parts.push((take, px, p.maker_bp));
                numpy.push((take_np, false));
                left -= take;
                left_np |= take_np;
                last_fill = Some(tt);
                if left <= 1e-12 {
                    break;
                }
            }
        }
        t = seg_end;
    }
    let passive = qty - if left > 0.0 { left } else { 0.0 };
    let crossed = left > 1e-12;
    if crossed {
        let (px, np) = taker(m, deadline, side, left, p)?;
        parts.push((left, px, p.taker_bp));
        numpy.push((left_np, np));
        last_fill = Some(deadline);
    }
    Some(MakerResult { parts, numpy, t_fill: last_fill, passive_qty: passive, crossed, mid0 })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queue_then_cross() {
        let bt = [0i64, 60_000, 120_000, 180_000, 240_000, 300_000];
        let bid = [100.0; 6];
        let ask = [100.1; 6];
        let bsz = [5.0; 6];
        // sellers print 3 then 4 at 100: the first 5 are the queue ahead, 2 reach us
        let tt = [1000i64, 2000, 3000];
        let tpx = [100.0, 100.0, 100.2];
        let tsz = [3.0, 4.0, 9.0];
        let tside = [-1i8, -1, 1];
        let m = MarketView { bt: &bt, bid: &bid, ask: &ask, bid_sz: &bsz, ask_sz: &bsz, tt: &tt, tpx: &tpx, tsz: &tsz, tside: &tside, kt: &[], kside: &[], kpx: &[], ksz: &[], tick: 0.1 };
        let p = MakerParams { requote_ms: 60_000, max_bbo_age_ms: 30_000, book_max_age_ms: 15_000, maker_bp: 1.5, taker_bp: 4.5 };
        let r = simulate(&m, 0, 1, 3.0, Policy { taker: false, cross_ms: 300_000, inside: false }, &p).unwrap();
        assert_eq!(r.parts[0], (2.0, 100.0, 1.5));
        assert!(r.crossed);
        assert_eq!(r.parts[1].0, 1.0);
        assert_eq!(r.parts[1].1, 100.1);
        assert_eq!(walk(Some(&[(1.0, 1.0), (2.0, 1.0)]), 0.0, 3.0), ((1.0 + 2.0 + 2.0) / 3.0, false));
    }
}
