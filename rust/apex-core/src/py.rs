//! The Python module `apex_core`. apex/core_bridge.py is its only caller: it converts frames to little-endian byte arrays
//! (`np.ascontiguousarray(x, "<f8").tobytes()`), which cross without a per-element conversion, and falls back to the Python code
//! whenever this module is missing or a kernel reports a case the Python would raise on.

use pyo3::exceptions::{PyArithmeticError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::fixed::Dec;
use crate::hl::{self, MarketKind};
use crate::{engine, flow_mm, maker_exec, pynum, tape};

fn f64s(b: &[u8]) -> PyResult<Vec<f64>> {
    if b.len() % 8 != 0 {
        return Err(PyValueError::new_err("float64 buffer length is not a multiple of 8"));
    }
    Ok(b.chunks_exact(8).map(|c| f64::from_le_bytes(c.try_into().expect("8 bytes"))).collect())
}

fn i64s(b: &[u8]) -> PyResult<Vec<i64>> {
    if b.len() % 8 != 0 {
        return Err(PyValueError::new_err("int64 buffer length is not a multiple of 8"));
    }
    Ok(b.chunks_exact(8).map(|c| i64::from_le_bytes(c.try_into().expect("8 bytes"))).collect())
}

fn i8s(b: &[u8]) -> Vec<i8> {
    b.iter().map(|x| *x as i8).collect()
}

fn bools(b: &[u8]) -> Vec<bool> {
    b.iter().map(|x| *x != 0).collect()
}

fn kind(spot: bool) -> MarketKind {
    if spot {
        MarketKind::Spot
    } else {
        MarketKind::Perp
    }
}

fn val<T, E: std::fmt::Display>(r: Result<T, E>) -> PyResult<T> {
    r.map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
fn version() -> &'static str {
    crate::VERSION
}

/// ccxt hyperliquid price_to_precision, as the decimal string.
#[pyfunction]
#[pyo3(signature = (px, sz_decimals, spot=false))]
fn price_to_precision(px: f64, sz_decimals: u32, spot: bool) -> PyResult<String> {
    Ok(val(hl::round_price_dec(val(Dec::from_f64(px))?, sz_decimals, kind(spot)))?.to_string())
}

/// ccxt hyperliquid amount_to_precision (reduce_only cuts toward zero instead), as the decimal string.
#[pyfunction]
#[pyo3(signature = (sz, sz_decimals, reduce_only=false))]
fn amount_to_precision(sz: f64, sz_decimals: u32, reduce_only: bool) -> PyResult<String> {
    Ok(val(hl::round_size_dec(val(Dec::from_f64(sz))?, sz_decimals, reduce_only))?.to_string())
}

#[pyfunction]
#[pyo3(signature = (px, sz_decimals, spot=false))]
fn price_to_precision_str(px: &str, sz_decimals: u32, spot: bool) -> PyResult<String> {
    val(hl::price_to_precision_str(px, sz_decimals, kind(spot)))
}

#[pyfunction]
#[pyo3(signature = (sz, sz_decimals, reduce_only=false))]
fn amount_to_precision_str(sz: &str, sz_decimals: u32, reduce_only: bool) -> PyResult<String> {
    val(hl::amount_to_precision_str(sz, sz_decimals, reduce_only))
}

#[pyfunction]
#[pyo3(signature = (mark, liq, sigma_1d, is_short=true))]
fn margin_distance_sigma(mark: &str, liq: &str, sigma_1d: &str, is_short: bool) -> PyResult<String> {
    val(hl::margin_distance_sigma(mark, liq, sigma_1d, is_short))
}

#[pyfunction]
fn reduce_only_size(want: &str, position: &str, sz_decimals: u32) -> PyResult<String> {
    let w = val(crate::fixed::Qty::parse(want))?;
    let p = val(crate::fixed::Qty::parse(position))?;
    Ok(hl::reduce_only_size(w, p, sz_decimals).to_string())
}

#[pyfunction]
#[pyo3(signature = (px, sz_decimals, spot=false))]
fn valid_price(px: &str, sz_decimals: u32, spot: bool) -> PyResult<bool> {
    Ok(hl::is_valid_price(val(crate::fixed::Price::parse(px))?, sz_decimals, kind(spot)))
}

#[pyfunction]
fn valid_size(sz: &str, sz_decimals: u32) -> PyResult<bool> {
    Ok(hl::is_valid_size(val(crate::fixed::Qty::parse(sz))?, sz_decimals))
}

#[pyfunction]
#[pyo3(signature = (px, sz, min_usd=hl::MIN_NOTIONAL_USD))]
fn notional_ok(px: &str, sz: &str, min_usd: i64) -> PyResult<bool> {
    Ok(hl::notional_ok(val(crate::fixed::Price::parse(px))?, val(crate::fixed::Qty::parse(sz))?, min_usd))
}

/// The shortest digits of a float (tests compare them with Python's repr).
#[pyfunction]
fn shortest(x: f64) -> PyResult<String> {
    Ok(val(Dec::from_f64(x))?.to_string())
}

#[pyfunction]
fn py_round(x: f64, nd: usize) -> f64 {
    pynum::py_round(x, nd)
}

#[pyfunction]
fn pairwise_sum(a: &[u8]) -> PyResult<f64> {
    Ok(pynum::pairwise_sum(&f64s(a)?))
}

/// flow_mm._depth_imbalance; returns float64 bytes.
#[pyfunction]
fn depth_imbalance<'py>(py: Python<'py>, b_t: &[u8], b_side: &[u8], b_px: &[u8], b_sz: &[u8], ts: &[u8], max_age_ms: i64) -> PyResult<Bound<'py, PyBytes>> {
    let v = flow_mm::depth_imbalance(&i64s(b_t)?, &i8s(b_side), &f64s(b_px)?, &f64s(b_sz)?, &i64s(ts)?, max_age_ms);
    let out: Vec<u8> = v.iter().flat_map(|x| x.to_le_bytes()).collect();
    Ok(PyBytes::new(py, &out))
}

type VariantRow = (String, f64, f64, f64, u64, f64, f64, f64, Vec<(u32, i8, f64)>);

/// flow_mm.simulate. `arrays` in order: t, mid, bid, ask, bid_sz, ask_sz, sigma, fwd, tr_t, tr_px, tr_sz, tr_side, pred, rnd_bid,
/// rnd_ask (pred empty when there is no model). `params`: step_ms, order_usd, max_units, gamma, kappa, tau_s, maker_bp, taker_bp.
/// Raises ArithmeticError where the Python would raise.
#[pyfunction]
fn flow_mm_simulate(arrays: Vec<Bound<'_, PyBytes>>, has_pred: bool, threshold: f64, params: (i64, f64, f64, f64, f64, f64, f64, f64), variants: Vec<String>) -> PyResult<Vec<VariantRow>> {
    if arrays.len() != 15 {
        return Err(PyValueError::new_err("flow_mm_simulate needs 15 arrays"));
    }
    let arrays: Vec<&[u8]> = arrays.iter().map(|b| b.as_bytes()).collect();
    let (t, tr_t) = (i64s(arrays[0])?, i64s(arrays[8])?);
    let f: Vec<Vec<f64>> = [1, 2, 3, 4, 5, 6, 7, 9, 10, 12].iter().map(|&i| f64s(arrays[i])).collect::<PyResult<_>>()?;
    let tr_side = i8s(arrays[11]);
    let (rb, ra) = (bools(arrays[13]), bools(arrays[14]));
    let n = t.len();
    if f[..7].iter().any(|c| c.len() != n) || rb.len() != n || ra.len() != n || (has_pred && f[9].len() != n) || f[7].len() != tr_t.len() || f[8].len() != tr_t.len() || tr_side.len() != tr_t.len() {
        return Err(PyValueError::new_err("array lengths disagree"));
    }
    let inp = flow_mm::FlowInput {
        t: &t,
        mid: &f[0],
        bid: &f[1],
        ask: &f[2],
        bid_sz: &f[3],
        ask_sz: &f[4],
        sigma: &f[5],
        fwd: &f[6],
        tr_t: &tr_t,
        tr_px: &f[7],
        tr_sz: &f[8],
        tr_side: &tr_side,
        pred: if has_pred { Some(&f[9]) } else { None },
        threshold,
        rnd_bid: &rb,
        rnd_ask: &ra,
    };
    let p = flow_mm::FlowParams { step_ms: params.0, order_usd: params.1, max_units: params.2, gamma: params.3, kappa: params.4, tau_s: params.5, maker_bp: params.6, taker_bp: params.7 };
    let res = flow_mm::simulate(&inp, &p, &variants).map_err(|_| PyArithmeticError::new_err("a case the Python raises on"))?;
    Ok(res
        .into_iter()
        .map(|r| (r.name, r.pnl, r.fees, r.notional, r.fills, r.markout_30s_bp, r.pnl_bp, r.end_units, r.fill_log.into_iter().map(|x| (x.k, x.side, x.px)).collect()))
        .collect())
}

type MakerOut = Option<(Vec<(f64, f64, f64)>, Vec<(bool, bool)>, Option<i64>, f64, bool, f64)>;

/// maker_exec.simulate's fill parts. `arrays`: bbo time, bid, ask, bid_sz, ask_sz; trades time, px, sz, side; book time, side, px,
/// sz. `policy`: taker, cross_ms, inside. `params`: requote_ms, max_bbo_age_ms, book_max_age_ms, maker_bp, taker_bp.
#[pyfunction]
fn maker_simulate(arrays: Vec<Bound<'_, PyBytes>>, tick: f64, t0: i64, side: i8, qty: f64, policy: (bool, i64, bool), params: (i64, i64, i64, f64, f64)) -> PyResult<MakerOut> {
    if arrays.len() != 13 {
        return Err(PyValueError::new_err("maker_simulate needs 13 arrays"));
    }
    let arrays: Vec<&[u8]> = arrays.iter().map(|b| b.as_bytes()).collect();
    let (bt, tt, kt) = (i64s(arrays[0])?, i64s(arrays[5])?, i64s(arrays[9])?);
    let f: Vec<Vec<f64>> = [1, 2, 3, 4, 6, 7, 11, 12].iter().map(|&i| f64s(arrays[i])).collect::<PyResult<_>>()?;
    let (tside, kside) = (i8s(arrays[8]), i8s(arrays[10]));
    if f[..4].iter().any(|c| c.len() != bt.len()) || f[4].len() != tt.len() || f[5].len() != tt.len() || tside.len() != tt.len() || kside.len() != kt.len() || f[6].len() != kt.len() || f[7].len() != kt.len() {
        return Err(PyValueError::new_err("array lengths disagree"));
    }
    let m = maker_exec::MarketView { bt: &bt, bid: &f[0], ask: &f[1], bid_sz: &f[2], ask_sz: &f[3], tt: &tt, tpx: &f[4], tsz: &f[5], tside: &tside, kt: &kt, kside: &kside, kpx: &f[6], ksz: &f[7], tick };
    let pol = maker_exec::Policy { taker: policy.0, cross_ms: policy.1, inside: policy.2 };
    let p = maker_exec::MakerParams { requote_ms: params.0, max_bbo_age_ms: params.1, book_max_age_ms: params.2, maker_bp: params.3, taker_bp: params.4 };
    Ok(maker_exec::simulate(&m, t0, side, qty, pol, &p).map(|r| (r.parts, r.numpy, r.t_fill, r.passive_qty, r.crossed, r.mid0)))
}

/// Replay book tape CSV bytes (tape_io.csv_bytes of each hour, concatenated per call in order). Returns the summary as JSON.
#[pyfunction]
#[pyo3(signature = (hours, max_gap_ms=tape::DEFAULT_MAX_GAP_MS))]
fn replay_book(hours: Vec<Bound<'_, PyBytes>>, max_gap_ms: i64) -> PyResult<String> {
    let mut r = tape::TapeReplay::new(max_gap_ms);
    for h in &hours {
        val(r.feed(h.as_bytes()))?;
    }
    val(serde_json::to_string(&r.finish()))
}

/// Replay a matching-engine log. spec: MarketSpec JSON; log: JSON lines of {"seq":..,"op":..}. Returns JSON with the state hash
/// and every outcome.
#[pyfunction]
#[pyo3(signature = (spec, log, audit=false))]
fn engine_replay(spec: &str, log: &str, audit: bool) -> PyResult<String> {
    let spec: engine::MarketSpec = val(serde_json::from_str(spec))?;
    let cmds: Vec<engine::Sequenced> = val(log.lines().filter(|l| !l.trim().is_empty()).map(serde_json::from_str).collect::<Result<_, _>>())?;
    let (e, out) = val(engine::replay(spec, &cmds, audit))?;
    let doc = serde_json::json!({"last_seq": e.last_seq(), "state_hash": crate::book::hex(&e.state_hash()), "outcomes": out});
    Ok(doc.to_string())
}

#[pymodule]
fn apex_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(version, m)?)?;
    m.add_function(wrap_pyfunction!(price_to_precision, m)?)?;
    m.add_function(wrap_pyfunction!(amount_to_precision, m)?)?;
    m.add_function(wrap_pyfunction!(price_to_precision_str, m)?)?;
    m.add_function(wrap_pyfunction!(amount_to_precision_str, m)?)?;
    m.add_function(wrap_pyfunction!(margin_distance_sigma, m)?)?;
    m.add_function(wrap_pyfunction!(reduce_only_size, m)?)?;
    m.add_function(wrap_pyfunction!(valid_price, m)?)?;
    m.add_function(wrap_pyfunction!(valid_size, m)?)?;
    m.add_function(wrap_pyfunction!(notional_ok, m)?)?;
    m.add_function(wrap_pyfunction!(shortest, m)?)?;
    m.add_function(wrap_pyfunction!(py_round, m)?)?;
    m.add_function(wrap_pyfunction!(pairwise_sum, m)?)?;
    m.add_function(wrap_pyfunction!(depth_imbalance, m)?)?;
    m.add_function(wrap_pyfunction!(flow_mm_simulate, m)?)?;
    m.add_function(wrap_pyfunction!(maker_simulate, m)?)?;
    m.add_function(wrap_pyfunction!(replay_book, m)?)?;
    m.add_function(wrap_pyfunction!(engine_replay, m)?)?;
    crate::speed_stack::pybind::register(m)?;
    crate::solana_amm::pybind::register(m)?;
    crate::multichain_amm::pybind::register(m)?;
    crate::fleet_kernels::pybind::register(m)?;
    crate::stage_kernels::pybind::register(m)?;
    Ok(())
}
