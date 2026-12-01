//! Safe Node-API kernel wrappers for all 13 `apex_core` hot-path kernels.
//!
//! Zero `unsafe` code, zero floating-point types (`f32`/`f64`), zero wall clocks, zero I/O,
//! zero secret/key handling. Every integer input is decoded strictly from JS `BigInt` or exact
//! ASCII base-10 integer strings (JS `number` floats are unconditionally refused), and every
//! integer output is returned as an exact JS `BigInt`.

#![forbid(unsafe_code)]

use std::ffi::CStr;

use apex_core::multichain_amm::{
    self, ClobLevel, CurveStableSwapPool, DeepBookClobPool, EvmTick, EvmV3V4Pool, MultiChainHop,
    WoofiPmmPool, MC_CURVE_MAX_ITERATIONS, MC_MAX_COINS, MC_MAX_HOPS, MC_MAX_LEVELS, MC_MAX_TICKS,
};
use apex_core::solana_amm::{
    self, Bin, ClmmPool, CpmmPool, DlmmFeeParams, DlmmPool, Hop, Tick, TransferFee, MAX_BINS,
    MAX_HOPS, MAX_TICKS,
};
use apex_core::speed_stack::{self, FAIL_INVALID_INPUT, JITO_EV_INVALID};

use crate::napi_sys::{CbInfo, Env, JsVal, NapiErr, NapiResult};

type MemeShieldInputs = (bool, bool, bool, u32, u32, u32, u64, u32, bool, bool);

fn expect_argc<const N: usize>(env: &Env, info: CbInfo, name: &str) -> NapiResult<[JsVal; N]> {
    let (argc, args) = env.get_cb_args::<N>(info)?;
    if argc != N {
        return Err(NapiErr::type_err(format!("{name} expects {N} argument(s), got {argc}")));
    }
    Ok(args)
}

fn opt_bool(env: &Env, obj: JsVal, key: &CStr, what: &str, default: bool) -> NapiResult<bool> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_bool(v, what),
    }
}

fn opt_u16(env: &Env, obj: JsVal, key: &CStr, what: &str, default: u16) -> NapiResult<u16> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_u16(v, what),
    }
}

fn opt_u32(env: &Env, obj: JsVal, key: &CStr, what: &str, default: u32) -> NapiResult<u32> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_u32(v, what),
    }
}

fn opt_u64(env: &Env, obj: JsVal, key: &CStr, what: &str, default: u64) -> NapiResult<u64> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_u64(v, what),
    }
}

fn opt_u128(env: &Env, obj: JsVal, key: &CStr, what: &str, default: u128) -> NapiResult<u128> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_u128(v, what),
    }
}

fn req_bool(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<bool> {
    env.get_bool(env.get_prop_req(obj, key, what)?, what)
}

fn req_u16(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<u16> {
    env.get_u16(env.get_prop_req(obj, key, what)?, what)
}

fn req_u32(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<u32> {
    env.get_u32(env.get_prop_req(obj, key, what)?, what)
}

fn req_u64(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<u64> {
    env.get_u64(env.get_prop_req(obj, key, what)?, what)
}

fn req_u128(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<u128> {
    env.get_u128(env.get_prop_req(obj, key, what)?, what)
}

fn req_i32(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<i32> {
    env.get_i32(env.get_prop_req(obj, key, what)?, what)
}

fn req_i64(env: &Env, obj: JsVal, key: &CStr, what: &str) -> NapiResult<i64> {
    env.get_i64(env.get_prop_req(obj, key, what)?, what)
}

// ------------------------------------------------------------------------------------------------ metadata & contracts
pub fn version(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(apex_core::VERSION)
}

pub fn speed_stack_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&speed_stack::contract())
}

pub fn solana_amm_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&solana_amm::contract())
}

pub fn multichain_amm_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&multichain_amm::contract())
}

// ------------------------------------------------------------------------------------------------ 1-3. speed_stack
fn meme_shield_result(env: &Env, passed: bool, fail_bitmask: u32) -> NapiResult<JsVal> {
    let out = env.create_object()?;
    env.set_prop(out, c"passed", env.create_bool(passed)?)?;
    env.set_prop(out, c"fail_bitmask", env.create_bigint_u32(fail_bitmask)?)?;
    Ok(out)
}

/// Kernel 1: Meme Shield instant hard-rejection bitmask (fails closed on bad types/ranges, never throws).
pub fn eval_meme_shield_bitmask(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let (argc, a) = env.get_cb_args::<10>(info)?;
    if argc != 10 {
        return meme_shield_result(env, false, FAIL_INVALID_INPUT);
    }
    let parsed = (|| -> NapiResult<MemeShieldInputs> {
        Ok((
            env.get_bool(a[0], "mint_auth_revoked")?,
            env.get_bool(a[1], "freeze_auth_revoked")?,
            env.get_bool(a[2], "lp_burned_or_locked")?,
            env.get_u32(a[3], "top10_bps")?,
            env.get_u32(a[4], "dev_hold_bps")?,
            env.get_u32(a[5], "bundler_bps")?,
            env.get_u64(a[6], "liquidity_usd_cents")?,
            env.get_u32(a[7], "tax_bps")?,
            env.get_bool(a[8], "honeypot_flag")?,
            env.get_bool(a[9], "wash_flag")?,
        ))
    })();
    match parsed {
        Ok((m, f, lp, top10, dev, bundler, liq, tax, honey, wash)) => {
            let (passed, mask) =
                speed_stack::eval_meme_shield_bitmask(m, f, lp, top10, dev, bundler, liq, tax, honey, wash);
            meme_shield_result(env, passed, mask)
        }
        Err(NapiErr::PendingException) => Err(NapiErr::PendingException),
        Err(_) => meme_shield_result(env, false, FAIL_INVALID_INPUT),
    }
}

fn jito_ev_result(env: &Env, passed: bool, net_lamports: i128) -> NapiResult<JsVal> {
    let out = env.create_object()?;
    env.set_prop(out, c"passed", env.create_bool(passed)?)?;
    env.set_prop(out, c"net_lamports", env.create_bigint_i128(net_lamports)?)?;
    Ok(out)
}

/// Kernel 2: Jito bundle checked i128 net EV in lamports (fails closed on bad types/ranges, never throws).
pub fn eval_jito_ev_lamports(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let (argc, a) = env.get_cb_args::<5>(info)?;
    if argc != 5 {
        return jito_ev_result(env, false, JITO_EV_INVALID);
    }
    let parsed = (|| -> NapiResult<(i128, i128, i128, i128, i128)> {
        Ok((
            env.get_i128(a[0], "gross_edge_lamports")?,
            env.get_i128(a[1], "jito_tip_lamports")?,
            env.get_i128(a[2], "priority_fee_lamports")?,
            env.get_i128(a[3], "base_fee_lamports")?,
            env.get_i128(a[4], "min_net_lamports")?,
        ))
    })();
    match parsed {
        Ok((gross, tip, prio, base, floor)) => {
            let (passed, net) = speed_stack::eval_jito_ev_lamports(gross, tip, prio, base, floor);
            jito_ev_result(env, passed, net)
        }
        Err(NapiErr::PendingException) => Err(NapiErr::PendingException),
        Err(_) => jito_ev_result(env, false, JITO_EV_INVALID),
    }
}

/// Kernel 3: Hyperliquid post-only (ALO) maker price snapped to exact venue rules.
pub fn hl_alo_maker_price_str(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [bid_v, ask_v, buy_v, tick_v, sig_v, dec_v] = expect_argc::<6>(env, info, "hl_alo_maker_price_str")?;
    let bid = env.get_decimal_text(bid_v, "best_bid")?;
    let ask = env.get_decimal_text(ask_v, "best_ask")?;
    let is_buy = env.get_bool(buy_v, "is_buy")?;
    let tick = env.get_decimal_text(tick_v, "tick")?;
    let sig_figs = env.get_u32(sig_v, "sig_figs")?;
    let max_decimals = env.get_u32(dec_v, "max_decimals")?;
    let price = speed_stack::hl_alo_maker_price_str(&bid, &ask, is_buy, &tick, sig_figs, max_decimals)
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    env.create_string(&price)
}

// ------------------------------------------------------------------------------------------------ 4-8. solana_amm
fn parse_transfer_fees(env: &Env, obj: JsVal) -> NapiResult<(TransferFee, TransferFee)> {
    let transfer_in = TransferFee {
        bps: opt_u16(env, obj, c"transfer_fee_in_bps", "transfer_fee_in_bps", 0)?,
        max_fee: opt_u64(env, obj, c"transfer_fee_in_max", "transfer_fee_in_max", u64::MAX)?,
    };
    let transfer_out = TransferFee {
        bps: opt_u16(env, obj, c"transfer_fee_out_bps", "transfer_fee_out_bps", 0)?,
        max_fee: opt_u64(env, obj, c"transfer_fee_out_max", "transfer_fee_out_max", u64::MAX)?,
    };
    Ok((transfer_in, transfer_out))
}

fn parse_cpmm_pool(env: &Env, val: JsVal) -> NapiResult<CpmmPool> {
    let obj = env.expect_object(val, "CPMM pool")?;
    let (transfer_in, transfer_out) = parse_transfer_fees(env, obj)?;
    Ok(CpmmPool {
        reserve_in: req_u64(env, obj, c"reserve_in", "reserve_in")?,
        reserve_out: req_u64(env, obj, c"reserve_out", "reserve_out")?,
        fee_num: req_u64(env, obj, c"fee_num", "fee_num")?,
        fee_den: req_u64(env, obj, c"fee_den", "fee_den")?,
        fee_on_output: opt_bool(env, obj, c"fee_on_output", "fee_on_output", false)?,
        transfer_in,
        transfer_out,
    })
}

fn parse_clmm_tick(env: &Env, val: JsVal) -> NapiResult<Tick> {
    if env.is_array(val)? {
        let len = env.expect_array_len(val, "a tick", 2)?;
        if len != 2 {
            return Err(NapiErr::range_err("a tick has 2 fields"));
        }
        Ok(Tick {
            sqrt_price_x64: env.get_u128(env.get_element(val, 0)?, "tick sqrt_price_x64")?,
            liquidity_net: env.get_i128(env.get_element(val, 1)?, "tick liquidity_net")?,
        })
    } else {
        let obj = env.expect_object(val, "a tick")?;
        Ok(Tick {
            sqrt_price_x64: req_u128(env, obj, c"sqrt_price_x64", "tick sqrt_price_x64")?,
            liquidity_net: env.get_i128(
                env.get_prop_req(obj, c"liquidity_net", "tick liquidity_net")?,
                "tick liquidity_net",
            )?,
        })
    }
}

fn parse_clmm_pool(env: &Env, val: JsVal) -> NapiResult<ClmmPool> {
    let obj = env.expect_object(val, "CLMM pool")?;
    let ticks_val = env.get_prop_req(obj, c"ticks", "ticks")?;
    let n_ticks = env.expect_array_len(ticks_val, "ticks", MAX_TICKS)?;
    let mut ticks = Vec::with_capacity(n_ticks);
    for i in 0..n_ticks {
        ticks.push(parse_clmm_tick(env, env.get_element(ticks_val, i as u32)?)?);
    }
    let segment_fee_ppm = match env.get_prop_opt(obj, c"segment_fee_ppm")? {
        None => Vec::new(),
        Some(seg_val) => {
            let n_seg = env.expect_array_len(seg_val, "segment_fee_ppm", MAX_TICKS + 1)?;
            let mut seg = Vec::with_capacity(n_seg);
            for i in 0..n_seg {
                seg.push(env.get_u32(env.get_element(seg_val, i as u32)?, "segment fee_ppm")?);
            }
            seg
        }
    };
    let (transfer_in, transfer_out) = parse_transfer_fees(env, obj)?;
    Ok(ClmmPool {
        sqrt_price_x64: req_u128(env, obj, c"sqrt_price_x64", "sqrt_price_x64")?,
        liquidity: req_u128(env, obj, c"liquidity", "liquidity")?,
        ticks,
        a_to_b: req_bool(env, obj, c"a_to_b", "a_to_b")?,
        fee_ppm: req_u32(env, obj, c"fee_ppm", "fee_ppm")?,
        sqrt_price_limit_x64: req_u128(env, obj, c"sqrt_price_limit_x64", "sqrt_price_limit_x64")?,
        segment_fee_ppm,
        transfer_in,
        transfer_out,
    })
}

fn parse_dlmm_bin(env: &Env, val: JsVal) -> NapiResult<Bin> {
    if env.is_array(val)? {
        let len = env.expect_array_len(val, "a bin", 4)?;
        if len != 4 {
            return Err(NapiErr::range_err("a bin has 4 fields"));
        }
        Ok(Bin {
            bin_id: env.get_i32(env.get_element(val, 0)?, "bin_id")?,
            price_x64: env.get_u128(env.get_element(val, 1)?, "bin price_x64")?,
            reserve_x: env.get_u64(env.get_element(val, 2)?, "bin reserve_x")?,
            reserve_y: env.get_u64(env.get_element(val, 3)?, "bin reserve_y")?,
        })
    } else {
        let obj = env.expect_object(val, "a bin")?;
        Ok(Bin {
            bin_id: req_i32(env, obj, c"bin_id", "bin_id")?,
            price_x64: req_u128(env, obj, c"price_x64", "bin price_x64")?,
            reserve_x: req_u64(env, obj, c"reserve_x", "bin reserve_x")?,
            reserve_y: req_u64(env, obj, c"reserve_y", "bin reserve_y")?,
        })
    }
}

fn parse_dlmm_pool(env: &Env, val: JsVal) -> NapiResult<DlmmPool> {
    let obj = env.expect_object(val, "DLMM pool")?;
    let bins_val = env.get_prop_req(obj, c"bins", "bins")?;
    let n_bins = env.expect_array_len(bins_val, "bins", MAX_BINS)?;
    let mut bins = Vec::with_capacity(n_bins);
    for i in 0..n_bins {
        bins.push(parse_dlmm_bin(env, env.get_element(bins_val, i as u32)?)?);
    }
    let (transfer_in, transfer_out) = parse_transfer_fees(env, obj)?;
    Ok(DlmmPool {
        active_id: req_i32(env, obj, c"active_id", "active_id")?,
        bin_step: req_u16(env, obj, c"bin_step", "bin_step")?,
        bins,
        swap_for_y: req_bool(env, obj, c"swap_for_y", "swap_for_y")?,
        clock_unix_ts: req_i64(env, obj, c"clock_unix_ts", "clock_unix_ts")?,
        params: DlmmFeeParams {
            base_factor: req_u16(env, obj, c"base_factor", "base_factor")?,
            filter_period: req_u16(env, obj, c"filter_period", "filter_period")?,
            decay_period: req_u16(env, obj, c"decay_period", "decay_period")?,
            reduction_factor: req_u16(env, obj, c"reduction_factor", "reduction_factor")?,
            variable_fee_control: req_u32(env, obj, c"variable_fee_control", "variable_fee_control")?,
            max_volatility_accumulator: req_u32(
                env,
                obj,
                c"max_volatility_accumulator",
                "max_volatility_accumulator",
            )?,
            volatility_accumulator: req_u32(
                env,
                obj,
                c"volatility_accumulator",
                "volatility_accumulator",
            )?,
            volatility_reference: req_u32(env, obj, c"volatility_reference", "volatility_reference")?,
            index_reference: req_i32(env, obj, c"index_reference", "index_reference")?,
            last_update_timestamp: req_i64(env, obj, c"last_update_timestamp", "last_update_timestamp")?,
        },
        transfer_in,
        transfer_out,
    })
}

/// Kernel 4: Solana concentrated-liquidity (Orca Whirlpool / Raydium CLMM) multi-tick quote.
pub fn solana_clmm_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "solana_clmm_quote")?;
    let amount_in = env.get_u64(amt_v, "amount_in")?;
    let pool = parse_clmm_pool(env, pool_v)?;
    let q = solana_amm::clmm_quote(&pool, amount_in).map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_in_pool", env.create_bigint_u64(q.amount_in_pool)?)?;
    env.set_prop(out, c"amount_in_used", env.create_bigint_u64(q.amount_in_used)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u64(q.fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u64(q.amount_out)?)?;
    env.set_prop(out, c"amount_out_net", env.create_bigint_u64(q.amount_out_net)?)?;
    env.set_prop(out, c"sqrt_price_end_x64", env.create_bigint_u128(q.sqrt_price_end_x64)?)?;
    env.set_prop(out, c"liquidity_end", env.create_bigint_u128(q.liquidity_end)?)?;
    env.set_prop(out, c"ticks_crossed", env.create_bigint_u32(q.ticks_crossed)?)?;
    env.set_prop(out, c"exhausted", env.create_bool(q.exhausted)?)?;
    Ok(out)
}

/// Kernel 5: Solana Meteora DLMM discrete-bin quote with clock-pinned dynamic volatility fee.
pub fn solana_dlmm_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "solana_dlmm_quote")?;
    let amount_in = env.get_u64(amt_v, "amount_in")?;
    let pool = parse_dlmm_pool(env, pool_v)?;
    let q = solana_amm::dlmm_quote(&pool, amount_in).map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_in_pool", env.create_bigint_u64(q.amount_in_pool)?)?;
    env.set_prop(out, c"amount_in_used", env.create_bigint_u64(q.amount_in_used)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u64(q.fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u64(q.amount_out)?)?;
    env.set_prop(out, c"amount_out_net", env.create_bigint_u64(q.amount_out_net)?)?;
    env.set_prop(out, c"active_id_end", env.create_bigint_i32(q.active_id_end)?)?;
    env.set_prop(out, c"bins_used", env.create_bigint_u32(q.bins_used)?)?;
    env.set_prop(out, c"exhausted", env.create_bool(q.exhausted)?)?;
    env.set_prop(
        out,
        c"volatility_accumulator_end",
        env.create_bigint_u32(q.volatility_accumulator_end)?,
    )?;
    Ok(out)
}

/// Kernel 6: Solana constant-product (Raydium AMM v4 / CPMM / PumpSwap) quote.
pub fn solana_cpmm_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "solana_cpmm_quote")?;
    let amount_in = env.get_u64(amt_v, "amount_in")?;
    let pool = parse_cpmm_pool(env, pool_v)?;
    let q = solana_amm::cpmm_quote(&pool, amount_in).map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_in_pool", env.create_bigint_u64(q.amount_in_pool)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u64(q.fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u64(q.amount_out)?)?;
    env.set_prop(out, c"amount_out_net", env.create_bigint_u64(q.amount_out_net)?)?;
    Ok(out)
}

/// Kernel 7: Solana 2-4 hop fee-adjusted Q64.64 cycle prescreen.
pub fn solana_cycle_prescreen(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [hops_v] = expect_argc::<1>(env, info, "solana_cycle_prescreen")?;
    let n_hops = env.expect_array_len(hops_v, "hops", MAX_HOPS)?;
    let mut hops = Vec::with_capacity(n_hops);
    for i in 0..n_hops {
        let item = env.get_element(hops_v, i as u32)?;
        let row = if env.is_array(item)? {
            let len = env.expect_array_len(item, "a prescreen hop", 3)?;
            if len != 3 {
                return Err(NapiErr::range_err("a prescreen hop has 3 fields"));
            }
            (
                env.get_u128(env.get_element(item, 0)?, "price_q64")?,
                env.get_u64(env.get_element(item, 1)?, "fee_num")?,
                env.get_u64(env.get_element(item, 2)?, "fee_den")?,
            )
        } else {
            let obj = env.expect_object(item, "a prescreen hop")?;
            (
                req_u128(env, obj, c"price_q64", "price_q64")?,
                req_u64(env, obj, c"fee_num", "fee_num")?,
                req_u64(env, obj, c"fee_den", "fee_den")?,
            )
        };
        hops.push(row);
    }
    let (passed, product_q64) =
        solana_amm::cycle_fee_prescreen(&hops).map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"passed", env.create_bool(passed)?)?;
    env.set_prop(out, c"product_q64", env.create_bigint_u128(product_q64)?)?;
    Ok(out)
}

fn parse_solana_hop(env: &Env, val: JsVal) -> NapiResult<Hop> {
    let obj = env.expect_object(val, "a Solana cycle hop")?;
    let kind = env.get_string_capped(env.get_prop_req(obj, c"kind", "hop kind")?, "hop kind", 32)?;
    match kind.as_str() {
        "cpmm" => Ok(Hop::Cpmm(parse_cpmm_pool(env, obj)?)),
        "clmm" => Ok(Hop::Clmm(parse_clmm_pool(env, obj)?)),
        "dlmm" => Ok(Hop::Dlmm(parse_dlmm_pool(env, obj)?)),
        _ => Err(NapiErr::range_err("a hop's kind is cpmm, clmm or dlmm")),
    }
}

/// Kernel 8: Solana 2-4 hop mixed-AMM optimal flash borrow solver.
pub fn solana_optimal_cycle_borrow(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [hops_v, num_v, den_v, ref_v, min_v, max_v] =
        expect_argc::<6>(env, info, "solana_optimal_cycle_borrow")?;
    let n_hops = env.expect_array_len(hops_v, "hops", MAX_HOPS)?;
    let mut hops = Vec::with_capacity(n_hops);
    for i in 0..n_hops {
        hops.push(parse_solana_hop(env, env.get_element(hops_v, i as u32)?)?);
    }
    let flash_fee_num = env.get_u64(num_v, "flash_fee_num")?;
    let flash_fee_den = env.get_u64(den_v, "flash_fee_den")?;
    let flash_referral_bps = env.get_u16(ref_v, "flash_referral_bps")?;
    let borrow_min = env.get_u64(min_v, "borrow_min")?;
    let borrow_max = env.get_u64(max_v, "borrow_max")?;
    let r = solana_amm::optimal_cycle_borrow(
        &hops,
        flash_fee_num,
        flash_fee_den,
        flash_referral_bps,
        borrow_min,
        borrow_max,
    )
    .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"borrow", env.create_bigint_u64(r.borrow)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u64(r.amount_out)?)?;
    env.set_prop(out, c"flash_fee", env.create_bigint_u128(r.flash_fee)?)?;
    env.set_prop(out, c"profit", env.create_bigint_i128(r.profit)?)?;
    env.set_prop(out, c"evaluations", env.create_bigint_u32(r.evaluations)?)?;
    let closed_v = match r.closed_form_borrow {
        Some(v) => env.create_bigint_u64(v)?,
        None => env.create_null()?,
    };
    env.set_prop(out, c"closed_form_borrow", closed_v)?;
    env.set_prop(out, c"profitable", env.create_bool(r.profit > 0)?)?;
    Ok(out)
}

// ------------------------------------------------------------------------------------------------ 9-13. multichain_amm
fn parse_evm_tick(env: &Env, val: JsVal) -> NapiResult<EvmTick> {
    if env.is_array(val)? {
        let len = env.expect_array_len(val, "a tick", 2)?;
        if len != 2 {
            return Err(NapiErr::range_err("a tick has 2 fields"));
        }
        Ok(EvmTick {
            sqrt_price_x96: env.get_u128(env.get_element(val, 0)?, "tick sqrt_price_x96")?,
            liquidity_net: env.get_i128(env.get_element(val, 1)?, "tick liquidity_net")?,
        })
    } else {
        let obj = env.expect_object(val, "a tick")?;
        Ok(EvmTick {
            sqrt_price_x96: req_u128(env, obj, c"sqrt_price_x96", "tick sqrt_price_x96")?,
            liquidity_net: env.get_i128(
                env.get_prop_req(obj, c"liquidity_net", "tick liquidity_net")?,
                "tick liquidity_net",
            )?,
        })
    }
}

fn parse_evm_pool(env: &Env, val: JsVal) -> NapiResult<EvmV3V4Pool> {
    let obj = env.expect_object(val, "EVM V3/V4 pool")?;
    let ticks_val = env.get_prop_req(obj, c"ticks", "ticks")?;
    let n_ticks = env.expect_array_len(ticks_val, "ticks", MC_MAX_TICKS)?;
    let mut ticks = Vec::with_capacity(n_ticks);
    for i in 0..n_ticks {
        ticks.push(parse_evm_tick(env, env.get_element(ticks_val, i as u32)?)?);
    }
    Ok(EvmV3V4Pool {
        sqrt_price_x96: req_u128(env, obj, c"sqrt_price_x96", "sqrt_price_x96")?,
        liquidity: req_u128(env, obj, c"liquidity", "liquidity")?,
        ticks,
        zero_for_one: req_bool(env, obj, c"zero_for_one", "zero_for_one")?,
        fee_ppm: req_u32(env, obj, c"fee_ppm", "fee_ppm")?,
        hook_fee_ppm: opt_u32(env, obj, c"hook_fee_ppm", "hook_fee_ppm", 0)?,
        sqrt_price_limit_x96: req_u128(env, obj, c"sqrt_price_limit_x96", "sqrt_price_limit_x96")?,
    })
}

fn parse_curve_pool(env: &Env, val: JsVal) -> NapiResult<CurveStableSwapPool> {
    let obj = env.expect_object(val, "Curve StableSwap pool")?;
    let bal_val = env.get_prop_req(obj, c"balances", "balances")?;
    let n_bal = env.expect_array_len(bal_val, "balances", MC_MAX_COINS)?;
    let mut balances = Vec::with_capacity(n_bal);
    for i in 0..n_bal {
        balances.push(env.get_u128(env.get_element(bal_val, i as u32)?, "balance")?);
    }
    let precision_multipliers = match env.get_prop_opt(obj, c"precision_multipliers")? {
        None => vec![1u128; n_bal],
        Some(v) if env.is_null(v)? => vec![1u128; n_bal],
        Some(m_val) => {
            let n_mul = env.expect_array_len(m_val, "precision_multipliers", MC_MAX_COINS)?;
            let mut muls = Vec::with_capacity(n_mul);
            for i in 0..n_mul {
                muls.push(env.get_u128(env.get_element(m_val, i as u32)?, "precision_multiplier")?);
            }
            muls
        }
    };
    Ok(CurveStableSwapPool {
        balances,
        precision_multipliers,
        coin_in: req_u32(env, obj, c"coin_in", "coin_in")? as usize,
        coin_out: req_u32(env, obj, c"coin_out", "coin_out")? as usize,
        a_precise: req_u64(env, obj, c"a_precise", "a_precise")?,
        fee_ppm: req_u32(env, obj, c"fee_ppm", "fee_ppm")?,
        offpeg_fee_multiplier_ppm: opt_u32(
            env,
            obj,
            c"offpeg_fee_multiplier_ppm",
            "offpeg_fee_multiplier_ppm",
            0,
        )?,
        max_iterations: opt_u32(
            env,
            obj,
            c"max_iterations",
            "max_iterations",
            MC_CURVE_MAX_ITERATIONS,
        )?,
    })
}

fn parse_woofi_pool(env: &Env, val: JsVal) -> NapiResult<WoofiPmmPool> {
    let obj = env.expect_object(val, "WOOFi PMM pool")?;
    Ok(WoofiPmmPool {
        oracle_price_e18: req_u128(env, obj, c"oracle_price_e18", "oracle_price_e18")?,
        spread_e18: req_u128(env, obj, c"spread_e18", "spread_e18")?,
        coeff_e18: req_u128(env, obj, c"coeff_e18", "coeff_e18")?,
        max_gamma_e18: req_u128(env, obj, c"max_gamma_e18", "max_gamma_e18")?,
        max_notional_swap: req_u128(env, obj, c"max_notional_swap", "max_notional_swap")?,
        base_reserve: req_u128(env, obj, c"base_reserve", "base_reserve")?,
        quote_reserve: req_u128(env, obj, c"quote_reserve", "quote_reserve")?,
        fee_rate_1e5: req_u32(env, obj, c"fee_rate_1e5", "fee_rate_1e5")?,
        sell_base: req_bool(env, obj, c"sell_base", "sell_base")?,
        clock_unix_ts: req_i64(env, obj, c"clock_unix_ts", "clock_unix_ts")?,
        oracle_timestamp: req_i64(env, obj, c"oracle_timestamp", "oracle_timestamp")?,
        max_oracle_age_secs: req_u64(env, obj, c"max_oracle_age_secs", "max_oracle_age_secs")?,
    })
}

fn parse_clob_level(env: &Env, val: JsVal) -> NapiResult<ClobLevel> {
    if env.is_array(val)? {
        let len = env.expect_array_len(val, "a level", 2)?;
        if len != 2 {
            return Err(NapiErr::range_err("a level has 2 fields"));
        }
        Ok(ClobLevel {
            price_q64: env.get_u128(env.get_element(val, 0)?, "level price_q64")?,
            qty: env.get_u128(env.get_element(val, 1)?, "level qty")?,
        })
    } else {
        let obj = env.expect_object(val, "a level")?;
        Ok(ClobLevel {
            price_q64: req_u128(env, obj, c"price_q64", "level price_q64")?,
            qty: req_u128(env, obj, c"qty", "level qty")?,
        })
    }
}

fn parse_deepbook_pool(env: &Env, val: JsVal) -> NapiResult<DeepBookClobPool> {
    let obj = env.expect_object(val, "DeepBook CLOB pool")?;
    let levels_val = env.get_prop_req(obj, c"levels", "levels")?;
    let n_levels = env.expect_array_len(levels_val, "levels", MC_MAX_LEVELS)?;
    let mut levels = Vec::with_capacity(n_levels);
    for i in 0..n_levels {
        levels.push(parse_clob_level(env, env.get_element(levels_val, i as u32)?)?);
    }
    Ok(DeepBookClobPool {
        levels,
        sell_base: req_bool(env, obj, c"sell_base", "sell_base")?,
        taker_fee_ppm: req_u32(env, obj, c"taker_fee_ppm", "taker_fee_ppm")?,
        lot_size: opt_u128(env, obj, c"lot_size", "lot_size", 1)?,
        min_size: opt_u128(env, obj, c"min_size", "min_size", 1)?,
    })
}

/// Kernel 9: EVM / HyperEVM Uniswap V3/V4 & Algebra Q64.96 multi-tick quote.
pub fn mc_evm_v3_v4_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "mc_evm_v3_v4_quote")?;
    let amount_in = env.get_u128(amt_v, "amount_in")?;
    let pool = parse_evm_pool(env, pool_v)?;
    let q = multichain_amm::evm_v3_v4_quote(&pool, amount_in)
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_in_used", env.create_bigint_u128(q.amount_in_used)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u128(q.fee)?)?;
    env.set_prop(out, c"hook_fee", env.create_bigint_u128(q.hook_fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u128(q.amount_out)?)?;
    env.set_prop(out, c"sqrt_price_end_x96", env.create_bigint_u128(q.sqrt_price_end_x96)?)?;
    env.set_prop(out, c"liquidity_end", env.create_bigint_u128(q.liquidity_end)?)?;
    env.set_prop(out, c"ticks_crossed", env.create_bigint_u32(q.ticks_crossed)?)?;
    env.set_prop(out, c"exhausted", env.create_bool(q.exhausted)?)?;
    Ok(out)
}

/// Kernel 10: Curve StableSwap-NG exact Newton-Raphson quote (2..=4 coins).
pub fn mc_curve_stableswap_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "mc_curve_stableswap_quote")?;
    let amount_in = env.get_u128(amt_v, "amount_in")?;
    let pool = parse_curve_pool(env, pool_v)?;
    let q = multichain_amm::curve_stableswap_quote(&pool, amount_in)
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_out", env.create_bigint_u128(q.amount_out)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u128(q.fee)?)?;
    env.set_prop(out, c"effective_fee_ppm", env.create_bigint_u32(q.effective_fee_ppm)?)?;
    env.set_prop(out, c"d_invariant", env.create_bigint_u128(q.d_invariant)?)?;
    env.set_prop(out, c"iterations_d", env.create_bigint_u32(q.iterations_d)?)?;
    env.set_prop(out, c"iterations_y", env.create_bigint_u32(q.iterations_y)?)?;
    Ok(out)
}

/// Kernel 11: WOOFi WooPPV2 sPMM v2 exact 1e18 fixed-point quote.
pub fn mc_woofi_pmm_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "mc_woofi_pmm_quote")?;
    let amount_in = env.get_u128(amt_v, "amount_in")?;
    let pool = parse_woofi_pool(env, pool_v)?;
    let q = multichain_amm::woofi_pmm_quote(&pool, amount_in)
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"quote_notional", env.create_bigint_u128(q.quote_notional)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u128(q.fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u128(q.amount_out)?)?;
    env.set_prop(out, c"gamma_e18", env.create_bigint_u128(q.gamma_e18)?)?;
    env.set_prop(out, c"effective_factor_e18", env.create_bigint_u128(q.effective_factor_e18)?)?;
    Ok(out)
}

/// Kernel 12: Sui DeepBook V3 / CLOB level-walking exact-input quote.
pub fn mc_sui_deepbook_clob_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [amt_v, pool_v] = expect_argc::<2>(env, info, "mc_sui_deepbook_clob_quote")?;
    let amount_in = env.get_u128(amt_v, "amount_in")?;
    let pool = parse_deepbook_pool(env, pool_v)?;
    let q = multichain_amm::sui_deepbook_clob_quote(&pool, amount_in)
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"amount_in_used", env.create_bigint_u128(q.amount_in_used)?)?;
    env.set_prop(out, c"fee", env.create_bigint_u128(q.fee)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u128(q.amount_out)?)?;
    env.set_prop(out, c"levels_used", env.create_bigint_u32(q.levels_used)?)?;
    env.set_prop(out, c"last_price_q64", env.create_bigint_u128(q.last_price_q64)?)?;
    env.set_prop(out, c"exhausted", env.create_bool(q.exhausted)?)?;
    Ok(out)
}

fn parse_mc_hop(env: &Env, val: JsVal) -> NapiResult<MultiChainHop> {
    let obj = env.expect_object(val, "a multi-chain cycle hop")?;
    let kind = env.get_string_capped(env.get_prop_req(obj, c"kind", "hop kind")?, "hop kind", 32)?;
    match kind.as_str() {
        "evm_v3_v4" => Ok(MultiChainHop::EvmV3V4(parse_evm_pool(env, obj)?)),
        "curve_stableswap" => Ok(MultiChainHop::CurveStableswap(parse_curve_pool(env, obj)?)),
        "woofi_pmm" => Ok(MultiChainHop::WoofiPmm(parse_woofi_pool(env, obj)?)),
        "sui_deepbook_clob" => Ok(MultiChainHop::SuiDeepbookClob(parse_deepbook_pool(env, obj)?)),
        _ => Err(NapiErr::range_err(
            "a hop's kind is evm_v3_v4, curve_stableswap, woofi_pmm or sui_deepbook_clob",
        )),
    }
}

/// Kernel 13: Unified 2-4 hop mixed multi-chain cycle optimal flash borrow solver.
pub fn mc_optimal_multichain_cycle_borrow(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [hops_v, num_v, den_v, min_v, max_v] =
        expect_argc::<5>(env, info, "mc_optimal_multichain_cycle_borrow")?;
    let n_hops = env.expect_array_len(hops_v, "hops", MC_MAX_HOPS)?;
    let mut hops = Vec::with_capacity(n_hops);
    for i in 0..n_hops {
        hops.push(parse_mc_hop(env, env.get_element(hops_v, i as u32)?)?);
    }
    let flash_fee_num = env.get_u64(num_v, "flash_fee_num")?;
    let flash_fee_den = env.get_u64(den_v, "flash_fee_den")?;
    let borrow_min = env.get_u64(min_v, "borrow_min")?;
    let borrow_max = env.get_u64(max_v, "borrow_max")?;
    let r = multichain_amm::optimal_multichain_cycle_borrow(
        &hops,
        flash_fee_num,
        flash_fee_den,
        borrow_min,
        borrow_max,
    )
    .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"borrow", env.create_bigint_u64(r.borrow)?)?;
    env.set_prop(out, c"amount_out", env.create_bigint_u128(r.amount_out)?)?;
    env.set_prop(out, c"flash_fee", env.create_bigint_u128(r.flash_fee)?)?;
    env.set_prop(out, c"profit", env.create_bigint_i128(r.profit)?)?;
    env.set_prop(out, c"evaluations", env.create_bigint_u32(r.evaluations)?)?;
    env.set_prop(out, c"profitable", env.create_bool(r.profit > 0)?)?;
    Ok(out)
}
