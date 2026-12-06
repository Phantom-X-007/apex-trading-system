//! Safe Node-API kernel wrappers for all 20 `apex_core` hot-path kernels (13 AMM/speed-stack + 3 fleet kernels + the
//! Stage 1 Atom OEV bid / Felix batch kernel + the 3 Wave 67-Max JSON-ABI kernels).
//!
//! Zero `unsafe` code, zero floating-point types (`f32`/`f64`), zero wall clocks, zero I/O,
//! zero secret/key handling. Every integer input is decoded strictly from JS `BigInt` or exact
//! ASCII base-10 integer strings (JS `number` floats are unconditionally refused), and every
//! integer output is returned as an exact JS `BigInt`.

#![forbid(unsafe_code)]

use std::ffi::{CStr, CString};

use apex_core::fleet_kernels::{self, Erc4626Vault, HyperArbInput, OracleLag, PendlePt};
use apex_core::stage_kernels::{self, AtomBidInput, FelixTrove, SK_MAX_TROVES};
use apex_core::w67max_kernels;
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

fn opt_i64(env: &Env, obj: JsVal, key: &CStr, what: &str, default: i64) -> NapiResult<i64> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(default),
        Some(v) => env.get_i64(v, what),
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

pub fn solana_dlmm_fee_power_max(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_bigint_u32(u32::from(solana_amm::DLMM_MAX_BASE_FEE_POWER))
}

pub fn multichain_amm_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&multichain_amm::contract())
}

pub fn fleet_kernels_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&fleet_kernels::contract())
}

pub fn stage_kernels_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&stage_kernels::contract())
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
            base_fee_power_factor: u8::try_from(opt_u16(
                env, obj, c"base_fee_power_factor", "base_fee_power_factor", 0,
            )?).map_err(|_| NapiErr::range_err("base_fee_power_factor is out of range"))?,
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

// ------------------------------------------------------------------------------------------------ 14-16. fleet_kernels
/// An optional section: absent, `undefined` or `null` means "not requested".
fn opt_section(env: &Env, obj: JsVal, key: &CStr) -> NapiResult<Option<JsVal>> {
    match env.get_prop_opt(obj, key)? {
        None => Ok(None),
        Some(v) if env.is_null(v)? => Ok(None),
        Some(v) => Ok(Some(v)),
    }
}

fn parse_pendle_section(env: &Env, val: JsVal) -> NapiResult<PendlePt> {
    let obj = env.expect_object(val, "Pendle PT section")?;
    Ok(PendlePt {
        pt_to_sy_rate_e18: req_u128(env, obj, c"pt_to_sy_rate_e18", "pt_to_sy_rate_e18")?,
        sy_exchange_rate_e18: req_u128(env, obj, c"sy_exchange_rate_e18", "sy_exchange_rate_e18")?,
        expiry_ts: req_i64(env, obj, c"expiry_ts", "expiry_ts")?,
        now_ts: req_i64(env, obj, c"now_ts", "now_ts")?,
        reference_apr_bps: opt_i64(env, obj, c"reference_apr_bps", "reference_apr_bps", 0)?,
    })
}

fn parse_oracle_section(env: &Env, val: JsVal) -> NapiResult<OracleLag> {
    let obj = env.expect_object(val, "oracle-lag section")?;
    Ok(OracleLag {
        fast_price_e18: req_u128(env, obj, c"fast_price_e18", "fast_price_e18")?,
        fast_conf_e18: opt_u128(env, obj, c"fast_conf_e18", "fast_conf_e18", 0)?,
        fast_publish_ts: req_i64(env, obj, c"fast_publish_ts", "fast_publish_ts")?,
        slow_price_e18: req_u128(env, obj, c"slow_price_e18", "slow_price_e18")?,
        slow_updated_ts: req_i64(env, obj, c"slow_updated_ts", "slow_updated_ts")?,
        now_ts: req_i64(env, obj, c"now_ts", "now_ts")?,
        max_fast_age_secs: req_u64(env, obj, c"max_fast_age_secs", "max_fast_age_secs")?,
        max_slow_age_secs: req_u64(env, obj, c"max_slow_age_secs", "max_slow_age_secs")?,
        cost_bps: opt_u32(env, obj, c"cost_bps", "cost_bps", 0)?,
        min_edge_bps: req_u32(env, obj, c"min_edge_bps", "min_edge_bps")?,
    })
}

/// Kernel 14: OpenZeppelin ERC-4626 previews (+ optional Pendle PT implied APR and Pyth/Chainlink oracle-lag edge).
pub fn mc_erc4626_pendle_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [in_v] = expect_argc::<1>(env, info, "mc_erc4626_pendle_quote")?;
    let obj = env.expect_object(in_v, "ERC-4626 input")?;
    let vault = Erc4626Vault {
        total_assets: req_u128(env, obj, c"total_assets", "total_assets")?,
        total_supply: req_u128(env, obj, c"total_supply", "total_supply")?,
        decimals_offset: opt_u32(env, obj, c"decimals_offset", "decimals_offset", 0)?,
    };
    let assets_in = opt_u128(env, obj, c"assets_in", "assets_in", 0)?;
    let shares_in = opt_u128(env, obj, c"shares_in", "shares_in", 0)?;
    let pendle = match opt_section(env, obj, c"pendle")? {
        None => None,
        Some(v) => Some(parse_pendle_section(env, v)?),
    };
    let oracle = match opt_section(env, obj, c"oracle")? {
        None => None,
        Some(v) => Some(parse_oracle_section(env, v)?),
    };
    let q = fleet_kernels::erc4626_pendle_quote(&vault, assets_in, shares_in, pendle.as_ref(), oracle.as_ref())
        .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"preview_deposit", env.create_bigint_u128(q.vault.preview_deposit)?)?;
    env.set_prop(out, c"preview_mint", env.create_bigint_u128(q.vault.preview_mint)?)?;
    env.set_prop(out, c"preview_withdraw", env.create_bigint_u128(q.vault.preview_withdraw)?)?;
    env.set_prop(out, c"preview_redeem", env.create_bigint_u128(q.vault.preview_redeem)?)?;
    env.set_prop(out, c"assets_per_share_e18", env.create_bigint_u128(q.vault.assets_per_share_e18)?)?;
    let pendle_v = match q.pendle {
        None => env.create_null()?,
        Some(p) => {
            let o = env.create_object()?;
            env.set_prop(o, c"pt_to_asset_e18", env.create_bigint_u128(p.pt_to_asset_e18)?)?;
            env.set_prop(o, c"seconds_to_expiry", env.create_bigint_u64(p.seconds_to_expiry)?)?;
            env.set_prop(o, c"discount_to_par_e18", env.create_bigint_i128(p.discount_to_par_e18)?)?;
            env.set_prop(o, c"discount_to_par_bps", env.create_bigint_i128(p.discount_to_par_bps)?)?;
            env.set_prop(o, c"implied_apr_bps", env.create_bigint_i128(p.implied_apr_bps)?)?;
            env.set_prop(o, c"yield_spread_bps", env.create_bigint_i128(p.yield_spread_bps)?)?;
            o
        }
    };
    env.set_prop(out, c"pendle", pendle_v)?;
    let oracle_v = match q.oracle {
        None => env.create_null()?,
        Some(e) => {
            let o = env.create_object()?;
            env.set_prop(o, c"gap_bps", env.create_bigint_u128(e.gap_bps)?)?;
            env.set_prop(o, c"conf_adjusted_gap_bps", env.create_bigint_u128(e.conf_adjusted_gap_bps)?)?;
            env.set_prop(o, c"edge_bps", env.create_bigint_i128(e.edge_bps)?)?;
            env.set_prop(o, c"direction", env.create_bigint_i32(e.direction)?)?;
            env.set_prop(o, c"fast_age_secs", env.create_bigint_u64(e.fast_age_secs)?)?;
            env.set_prop(o, c"slow_age_secs", env.create_bigint_u64(e.slow_age_secs)?)?;
            env.set_prop(o, c"edge_ok", env.create_bool(e.edge_ok)?)?;
            o
        }
    };
    env.set_prop(out, c"oracle", oracle_v)?;
    Ok(out)
}

/// Kernel 15: Priority Gas Auction Tullock-Nash tip (fails closed: should_bid false, tip 0 on zero/negative EV).
pub fn mc_pga_nash_tip_wei(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [gross_v, gas_v, n_v, p_v, share_v] = expect_argc::<5>(env, info, "mc_pga_nash_tip_wei")?;
    let r = fleet_kernels::pga_nash_tip_wei(
        env.get_u128(gross_v, "gross_ev_wei")?,
        env.get_u128(gas_v, "base_gas_cost_wei")?,
        env.get_u32(n_v, "competitor_count")?,
        env.get_u32(p_v, "inclusion_prob_bps")?,
        env.get_u32(share_v, "max_tip_share_bps")?,
    )
    .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"tip_wei", env.create_bigint_u128(r.tip_wei)?)?;
    env.set_prop(out, c"net_ev_wei", env.create_bigint_i128(r.net_ev_wei)?)?;
    env.set_prop(out, c"should_bid", env.create_bool(r.should_bid)?)?;
    env.set_prop(out, c"prize_wei", env.create_bigint_u128(r.prize_wei)?)?;
    env.set_prop(out, c"nash_tip_wei", env.create_bigint_u128(r.nash_tip_wei)?)?;
    env.set_prop(out, c"tip_cap_wei", env.create_bigint_u128(r.tip_cap_wei)?)?;
    env.set_prop(out, c"win_prob_bps", env.create_bigint_u32(r.win_prob_bps)?)?;
    env.set_prop(out, c"capped", env.create_bool(r.capped)?)?;
    Ok(out)
}

/// Kernel 16: HyperCore perp/spot vs HyperEVM pool two-leg basis net-EV pricer (USD e6).
pub fn mc_hypercore_evm_arb_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [in_v] = expect_argc::<1>(env, info, "mc_hypercore_evm_arb_quote")?;
    let obj = env.expect_object(in_v, "HyperCore/HyperEVM arb input")?;
    let a = HyperArbInput {
        size_e18: req_u128(env, obj, c"size_e18", "size_e18")?,
        core_px_e18: req_u128(env, obj, c"core_px_e18", "core_px_e18")?,
        evm_px_e18: req_u128(env, obj, c"evm_px_e18", "evm_px_e18")?,
        buy_on_evm: req_bool(env, obj, c"buy_on_evm", "buy_on_evm")?,
        core_fee_ppm: req_u32(env, obj, c"core_fee_ppm", "core_fee_ppm")?,
        evm_fee_ppm: opt_u32(env, obj, c"evm_fee_ppm", "evm_fee_ppm", 0)?,
        slippage_bps: req_u32(env, obj, c"slippage_bps", "slippage_bps")?,
        gas_cost_wei: req_u128(env, obj, c"gas_cost_wei", "gas_cost_wei")?,
        hype_px_e18: req_u128(env, obj, c"hype_px_e18", "hype_px_e18")?,
        min_profit_usd_e6: opt_u128(env, obj, c"min_profit_usd_e6", "min_profit_usd_e6", 0)?,
        now_ms: req_i64(env, obj, c"now_ms", "now_ms")?,
        core_quote_ms: req_i64(env, obj, c"core_quote_ms", "core_quote_ms")?,
        evm_quote_ms: req_i64(env, obj, c"evm_quote_ms", "evm_quote_ms")?,
        hype_px_ms: req_i64(env, obj, c"hype_px_ms", "hype_px_ms")?,
        max_quote_age_ms: req_u64(env, obj, c"max_quote_age_ms", "max_quote_age_ms")?,
    };
    let q = fleet_kernels::hypercore_evm_arb_quote(&a).map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    env.set_prop(out, c"buy_px_e18", env.create_bigint_u128(q.buy_px_e18)?)?;
    env.set_prop(out, c"sell_px_e18", env.create_bigint_u128(q.sell_px_e18)?)?;
    env.set_prop(out, c"buy_notional_usd_e6", env.create_bigint_u128(q.buy_notional_usd_e6)?)?;
    env.set_prop(out, c"sell_notional_usd_e6", env.create_bigint_u128(q.sell_notional_usd_e6)?)?;
    env.set_prop(out, c"fees_usd_e6", env.create_bigint_u128(q.fees_usd_e6)?)?;
    env.set_prop(out, c"gas_usd_e6", env.create_bigint_u128(q.gas_usd_e6)?)?;
    env.set_prop(out, c"gross_pnl_usd_e6", env.create_bigint_i128(q.gross_pnl_usd_e6)?)?;
    env.set_prop(out, c"net_ev_usd_e6", env.create_bigint_i128(q.net_ev_usd_e6)?)?;
    env.set_prop(out, c"basis_bps", env.create_bigint_i128(q.basis_bps)?)?;
    env.set_prop(out, c"edge_bps", env.create_bigint_i128(q.edge_bps)?)?;
    env.set_prop(out, c"profitable", env.create_bool(q.profitable)?)?;
    Ok(out)
}

// ------------------------------------------------------------------------------------------------ 17. stage_kernels (Stage 1)
fn parse_atom_section(env: &Env, val: JsVal) -> NapiResult<AtomBidInput> {
    let obj = env.expect_object(val, "Atom OEV section")?;
    Ok(AtomBidInput {
        gross_bonus_wei: req_u128(env, obj, c"gross_bonus_wei", "gross_bonus_wei")?,
        cost_wei: opt_u128(env, obj, c"cost_wei", "cost_wei", 0)?,
        spent_today_wei: opt_u128(env, obj, c"spent_today_wei", "spent_today_wei", 0)?,
        token_raw_per_hype: req_u128(env, obj, c"token_raw_per_hype", "token_raw_per_hype")?,
        solvers: req_u32(env, obj, c"solvers", "solvers")?,
        share_floor_bps: req_u32(env, obj, c"share_floor_bps", "share_floor_bps")?,
        share_ceil_bps: req_u32(env, obj, c"share_ceil_bps", "share_ceil_bps")?,
        per_tx_bid_cap_wei: req_u128(env, obj, c"per_tx_bid_cap_wei", "per_tx_bid_cap_wei")?,
        daily_cap_wei: req_u128(env, obj, c"daily_cap_wei", "daily_cap_wei")?,
        min_profit_wei: req_u128(env, obj, c"min_profit_wei", "min_profit_wei")?,
        gas_units: opt_u128(env, obj, c"gas_units", "gas_units", 0)?,
    })
}

fn parse_felix_section(env: &Env, val: JsVal) -> NapiResult<(u32, u128, Vec<FelixTrove>)> {
    let obj = env.expect_object(val, "Felix batch section")?;
    let mcr_bp = req_u32(env, obj, c"mcr_bp", "mcr_bp")?;
    let min_profit_wei = opt_u128(env, obj, c"min_profit_wei", "min_profit_wei", 0)?;
    let troves_v = env.get_prop_req(obj, c"troves", "troves")?;
    let n = env.expect_array_len(troves_v, "troves", SK_MAX_TROVES)?;
    let mut troves = Vec::with_capacity(n);
    for i in 0..n {
        let t = env.expect_object(env.get_element(troves_v, i as u32)?, "a Felix trove")?;
        troves.push(FelixTrove {
            debt_wei: req_u128(env, t, c"debt_wei", "debt_wei")?,
            collateral_value_wei: req_u128(env, t, c"collateral_value_wei", "collateral_value_wei")?,
            liq_bonus_bp: req_u32(env, t, c"liq_bonus_bp", "liq_bonus_bp")?,
            gas_cost_wei: opt_u128(env, t, c"gas_cost_wei", "gas_cost_wei", 0)?,
        });
    }
    Ok((mcr_bp, min_profit_wei, troves))
}

/// An array-like object {"0": .., "1": .., length: n} (index.mjs turns it into an Array; this binding has no array maker).
fn array_like(env: &Env, items: Vec<JsVal>) -> NapiResult<JsVal> {
    let out = env.create_object()?;
    let n = items.len() as u64;
    for (i, v) in items.into_iter().enumerate() {
        let key = CString::new(i.to_string()).map_err(|_| NapiErr::error("array index key"))?;
        env.set_prop(out, key.as_c_str(), v)?;
    }
    env.set_prop(out, c"length", env.create_bigint_u64(n)?)?;
    Ok(out)
}

/// Kernel 17: RedStone Atom OEV sealed-bid Nash rule (bit for bit with mev_bot/v3/atom_oev_solver.mjs evalAtomBid) and a
/// Felix CDP trove batch scorer. Input `{ atom?: {...}, felix?: { mcr_bp, min_profit_wei?, troves: [...] } }`; each section
/// is optional (absent, `undefined` or `null`) and any section's refusal refuses the call (RangeError with the Rust text).
pub fn atom_oev_nash_bid_and_felix_batch(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    let [in_v] = expect_argc::<1>(env, info, "atom_oev_nash_bid_and_felix_batch")?;
    let obj = env.expect_object(in_v, "Atom/Felix input")?;
    let atom = match opt_section(env, obj, c"atom")? {
        None => None,
        Some(v) => Some(parse_atom_section(env, v)?),
    };
    let felix = match opt_section(env, obj, c"felix")? {
        None => None,
        Some(v) => Some(parse_felix_section(env, v)?),
    };
    let (a, f) = stage_kernels::atom_oev_nash_bid_and_felix_batch(
        atom.as_ref(),
        felix.as_ref().map(|(mcr, min, troves)| (*mcr, *min, troves.as_slice())),
    )
    .map_err(|e| NapiErr::range_err(e.to_string()))?;
    let out = env.create_object()?;
    let atom_v = match a {
        None => env.create_null()?,
        Some(b) => {
            let o = env.create_object()?;
            env.set_prop(o, c"should_bid", env.create_bool(b.should_bid)?)?;
            env.set_prop(o, c"reason", env.create_string(b.reason)?)?;
            env.set_prop(o, c"bid_wei", env.create_bigint_u128(b.bid_wei)?)?;
            env.set_prop(o, c"expected_net_profit_wei", env.create_bigint_u128(b.expected_net_profit_wei)?)?;
            env.set_prop(o, c"profit_per_gas_wei", env.create_bigint_u128(b.profit_per_gas_wei)?)?;
            env.set_prop(o, c"share_bps", env.create_bigint_u128(b.share_bps)?)?;
            env.set_prop(o, c"nash_share_bps", env.create_bigint_u128(b.nash_share_bps)?)?;
            env.set_prop(o, c"min_net_profit_token_raw", env.create_bigint_u128(b.min_net_profit_token_raw)?)?;
            env.set_prop(o, c"daily_remaining_cap_wei", env.create_bigint_u128(b.daily_remaining_cap_wei)?)?;
            o
        }
    };
    env.set_prop(out, c"atom", atom_v)?;
    let felix_v = match f {
        None => env.create_null()?,
        Some(batch) => {
            let mut rows = Vec::with_capacity(batch.troves.len());
            for s in &batch.troves {
                let o = env.create_object()?;
                env.set_prop(o, c"index", env.create_bigint_u32(s.index)?)?;
                env.set_prop(o, c"liquidatable", env.create_bool(s.liquidatable)?)?;
                env.set_prop(o, c"seized_wei", env.create_bigint_u128(s.seized_wei)?)?;
                env.set_prop(o, c"net_profit_wei", env.create_bigint_i128(s.net_profit_wei)?)?;
                env.set_prop(o, c"profitable", env.create_bool(s.profitable)?)?;
                rows.push(o);
            }
            let mut picked = Vec::with_capacity(batch.profitable_indices.len());
            for &i in &batch.profitable_indices {
                picked.push(env.create_bigint_u32(i)?);
            }
            let o = env.create_object()?;
            env.set_prop(o, c"troves", array_like(env, rows)?)?;
            env.set_prop(o, c"profitable_count", env.create_bigint_u64(picked.len() as u64)?)?;
            env.set_prop(o, c"profitable_indices", array_like(env, picked)?)?;
            env.set_prop(o, c"total_net_profit_wei", env.create_bigint_i128(batch.total_net_profit_wei)?)?;
            o
        }
    };
    env.set_prop(out, c"felix", felix_v)?;
    Ok(out)
}

// ------------------------------------------------------------------------------------------------ 18-20. w67max_kernels (JSON ABI)
/// Max JSON input accepted by the W67-Max kernels (a 256-cycle batch of 4-hop multi-tick pools fits well inside).
const W67_MAX_JSON_BYTES: usize = 8 * 1024 * 1024;

pub fn w67max_kernels_contract(env: &Env, _info: CbInfo) -> NapiResult<JsVal> {
    env.create_string(&w67max_kernels::contract())
}

/// One JSON string in, one JSON string out; every integer is a base-10 string. A refusal is a RangeError with the Rust text.
fn json_kernel(env: &Env, info: CbInfo, name: &str, f: fn(&str) -> Result<String, String>) -> NapiResult<JsVal> {
    let [in_v] = expect_argc::<1>(env, info, name)?;
    let text = env.get_string_capped(in_v, &format!("{name} input JSON"), W67_MAX_JSON_BYTES)?;
    let out = f(&text).map_err(NapiErr::range_err)?;
    env.create_string(&out)
}

/// Kernel 18: Curve StableSwap-NG exact get_D + get_y + dynamic-fee get_dy (bit for bit with stableswap_math.mjs).
pub fn curve_stableswap_ng_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    json_kernel(env, info, "curve_stableswap_ng_quote", w67max_kernels::curve_stableswap_ng_quote_json)
}

/// Kernel 19: exact multi-venue split-swap water-fill + pairwise refinement (bit for bit with quoteSplitExit).
pub fn split_swap_waterfill_quote(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    json_kernel(env, info, "split_swap_waterfill_quote", w67max_kernels::split_swap_waterfill_quote_json)
}

/// Kernel 20: batch 2..4-hop cycle exact rational pre-filter + multi-lender flash sizer (bit for bit with sizeFlashloan).
pub fn multihop_cycle_eval_and_size(env: &Env, info: CbInfo) -> NapiResult<JsVal> {
    json_kernel(env, info, "multihop_cycle_eval_and_size", w67max_kernels::multihop_cycle_eval_and_size_json)
}
