//! `apex_napi`: Native Node-API v8 cdylib exposing all 20 `apex_core` hot-path kernels to Node.js.
//!
//! Exports:
//!   Metadata & contracts:
//!     - `version`
//!     - `speed_stack_contract`
//!     - `solana_amm_contract`
//!     - `multichain_amm_contract`
//!     - `fleet_kernels_contract`
//!     - `stage_kernels_contract`
//!   Speed stack (3):
//!     - `eval_meme_shield_bitmask`
//!     - `eval_jito_ev_lamports`
//!     - `hl_alo_maker_price_str`
//!   Solana AMM (5):
//!     - `solana_clmm_quote`
//!     - `solana_dlmm_quote`
//!     - `solana_cpmm_quote`
//!     - `solana_cycle_prescreen`
//!     - `solana_optimal_cycle_borrow`
//!   Multi-chain AMM (5):
//!     - `mc_evm_v3_v4_quote`
//!     - `mc_curve_stableswap_quote`
//!     - `mc_woofi_pmm_quote`
//!     - `mc_sui_deepbook_clob_quote`
//!     - `mc_optimal_multichain_cycle_borrow`
//!   Fleet kernels (3):
//!     - `mc_erc4626_pendle_quote`
//!     - `mc_pga_nash_tip_wei`
//!     - `mc_hypercore_evm_arb_quote`
//!   Stage kernels (1, Stage 1 HyperEVM):
//!     - `atom_oev_nash_bid_and_felix_batch`
//!   Wave 67-Max kernels (3, JSON string in / JSON string out, contract `w67max_kernels_contract`):
//!     - `curve_stableswap_ng_quote`
//!     - `split_swap_waterfill_quote`
//!     - `multihop_cycle_eval_and_size`

mod kernels;
pub mod napi_sys;

use napi_sys::{init_module, trampoline, NapiCallbackInfo, NapiEnv, NapiValue};

macro_rules! napi_fn {
    ($cb:ident, $handler:path) => {
        unsafe extern "C" fn $cb(env: NapiEnv, info: NapiCallbackInfo) -> NapiValue {
            trampoline(env, info, $handler)
        }
    };
}

napi_fn!(cb_version, kernels::version);
napi_fn!(cb_speed_stack_contract, kernels::speed_stack_contract);
napi_fn!(cb_solana_amm_contract, kernels::solana_amm_contract);
napi_fn!(cb_solana_dlmm_fee_power_max, kernels::solana_dlmm_fee_power_max);
napi_fn!(cb_multichain_amm_contract, kernels::multichain_amm_contract);
napi_fn!(cb_fleet_kernels_contract, kernels::fleet_kernels_contract);
napi_fn!(cb_stage_kernels_contract, kernels::stage_kernels_contract);

napi_fn!(cb_eval_meme_shield_bitmask, kernels::eval_meme_shield_bitmask);
napi_fn!(cb_eval_jito_ev_lamports, kernels::eval_jito_ev_lamports);
napi_fn!(cb_hl_alo_maker_price_str, kernels::hl_alo_maker_price_str);

napi_fn!(cb_solana_clmm_quote, kernels::solana_clmm_quote);
napi_fn!(cb_solana_dlmm_quote, kernels::solana_dlmm_quote);
napi_fn!(cb_solana_cpmm_quote, kernels::solana_cpmm_quote);
napi_fn!(cb_solana_cycle_prescreen, kernels::solana_cycle_prescreen);
napi_fn!(cb_solana_optimal_cycle_borrow, kernels::solana_optimal_cycle_borrow);

napi_fn!(cb_mc_evm_v3_v4_quote, kernels::mc_evm_v3_v4_quote);
napi_fn!(cb_mc_curve_stableswap_quote, kernels::mc_curve_stableswap_quote);
napi_fn!(cb_mc_woofi_pmm_quote, kernels::mc_woofi_pmm_quote);
napi_fn!(cb_mc_sui_deepbook_clob_quote, kernels::mc_sui_deepbook_clob_quote);
napi_fn!(cb_mc_optimal_multichain_cycle_borrow, kernels::mc_optimal_multichain_cycle_borrow);

napi_fn!(cb_mc_erc4626_pendle_quote, kernels::mc_erc4626_pendle_quote);
napi_fn!(cb_mc_pga_nash_tip_wei, kernels::mc_pga_nash_tip_wei);
napi_fn!(cb_mc_hypercore_evm_arb_quote, kernels::mc_hypercore_evm_arb_quote);

napi_fn!(cb_atom_oev_nash_bid_and_felix_batch, kernels::atom_oev_nash_bid_and_felix_batch);

napi_fn!(cb_w67max_kernels_contract, kernels::w67max_kernels_contract);
napi_fn!(cb_curve_stableswap_ng_quote, kernels::curve_stableswap_ng_quote);
napi_fn!(cb_split_swap_waterfill_quote, kernels::split_swap_waterfill_quote);
napi_fn!(cb_multihop_cycle_eval_and_size, kernels::multihop_cycle_eval_and_size);

/// Node-API self-contained module API version declaration (N-API v8).
#[no_mangle]
pub extern "C" fn node_api_module_get_api_version_v1() -> i32 {
    8
}

/// Node-API context-aware module entry point (safe on main thread and worker threads).
///
/// # Safety
/// Invoked by Node.js with valid `env` and `exports` handles during native addon initialization.
#[no_mangle]
pub unsafe extern "C" fn napi_register_module_v1(env: NapiEnv, exports: NapiValue) -> NapiValue {
    init_module(env, exports, |e, exp| {
        e.export_fn(exp, c"version", cb_version)?;
        e.export_fn(exp, c"speed_stack_contract", cb_speed_stack_contract)?;
        e.export_fn(exp, c"solana_amm_contract", cb_solana_amm_contract)?;
        e.export_fn(exp, c"solana_dlmm_fee_power_max", cb_solana_dlmm_fee_power_max)?;
        e.export_fn(exp, c"multichain_amm_contract", cb_multichain_amm_contract)?;
        e.export_fn(exp, c"fleet_kernels_contract", cb_fleet_kernels_contract)?;
        e.export_fn(exp, c"stage_kernels_contract", cb_stage_kernels_contract)?;

        e.export_fn(exp, c"eval_meme_shield_bitmask", cb_eval_meme_shield_bitmask)?;
        e.export_fn(exp, c"eval_jito_ev_lamports", cb_eval_jito_ev_lamports)?;
        e.export_fn(exp, c"hl_alo_maker_price_str", cb_hl_alo_maker_price_str)?;

        e.export_fn(exp, c"solana_clmm_quote", cb_solana_clmm_quote)?;
        e.export_fn(exp, c"solana_dlmm_quote", cb_solana_dlmm_quote)?;
        e.export_fn(exp, c"solana_cpmm_quote", cb_solana_cpmm_quote)?;
        e.export_fn(exp, c"solana_cycle_prescreen", cb_solana_cycle_prescreen)?;
        e.export_fn(exp, c"solana_optimal_cycle_borrow", cb_solana_optimal_cycle_borrow)?;

        e.export_fn(exp, c"mc_evm_v3_v4_quote", cb_mc_evm_v3_v4_quote)?;
        e.export_fn(exp, c"mc_curve_stableswap_quote", cb_mc_curve_stableswap_quote)?;
        e.export_fn(exp, c"mc_woofi_pmm_quote", cb_mc_woofi_pmm_quote)?;
        e.export_fn(exp, c"mc_sui_deepbook_clob_quote", cb_mc_sui_deepbook_clob_quote)?;
        e.export_fn(
            exp,
            c"mc_optimal_multichain_cycle_borrow",
            cb_mc_optimal_multichain_cycle_borrow,
        )?;

        e.export_fn(exp, c"mc_erc4626_pendle_quote", cb_mc_erc4626_pendle_quote)?;
        e.export_fn(exp, c"mc_pga_nash_tip_wei", cb_mc_pga_nash_tip_wei)?;
        e.export_fn(exp, c"mc_hypercore_evm_arb_quote", cb_mc_hypercore_evm_arb_quote)?;

        e.export_fn(
            exp,
            c"atom_oev_nash_bid_and_felix_batch",
            cb_atom_oev_nash_bid_and_felix_batch,
        )?;

        e.export_fn(exp, c"w67max_kernels_contract", cb_w67max_kernels_contract)?;
        e.export_fn(exp, c"curve_stableswap_ng_quote", cb_curve_stableswap_ng_quote)?;
        e.export_fn(exp, c"split_swap_waterfill_quote", cb_split_swap_waterfill_quote)?;
        e.export_fn(exp, c"multihop_cycle_eval_and_size", cb_multihop_cycle_eval_and_size)?;
        Ok(())
    })
}
