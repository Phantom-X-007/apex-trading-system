// Golden generator: official Kamino-Finance/klend `libs/klend-interface` (pinned commit) decodes the committed mainnet
// fixture and builds the liquidation instruction sequence with `helpers::liquidate`. Prints JSON on stdout.
use base64::Engine;
use core::mem::offset_of;
use klend_interface::{
    helpers::liquidate, instructions::liquidate::{liquidate_obligation_and_redeem_reserve_collateral_v2, LiquidateObligationAndRedeemReserveCollateralV2Accounts},
    pda, state::{LendingMarket, Obligation, ObligationCollateral, ObligationLiquidity, Reserve},
    FarmsAccounts, ObligationInfo, ReserveInfo, TOKEN_PROGRAM_ID,
};
use solana_pubkey::Pubkey;
use std::str::FromStr;

fn ata(owner: &Pubkey, mint: &Pubkey, tp: &Pubkey) -> Pubkey {
    let ata_prog = Pubkey::from_str("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL").unwrap();
    Pubkey::find_program_address(&[owner.as_ref(), tp.as_ref(), mint.as_ref()], &ata_prog).0
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let fx: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&args[1]).unwrap()).unwrap();
    let liquidity_amount: u64 = args[2].parse().unwrap();
    let min_received: u64 = args[3].parse().unwrap();
    let b64 = base64::engine::general_purpose::STANDARD;
    let ob_addr = Pubkey::from_str(fx["obligation"]["address"].as_str().unwrap()).unwrap();
    let ob_bytes = b64.decode(fx["obligation"]["data"].as_str().unwrap()).unwrap();
    let ob: &Obligation = klend_interface::from_account_data::<Obligation>(&ob_bytes).unwrap();
    let oinfo = ObligationInfo::from_obligation(ob_addr, ob);
    let mut reserves: Vec<(Pubkey, Reserve, ReserveInfo)> = vec![];
    let mut market: Option<LendingMarket> = None;
    for a in fx["accounts"].as_array().unwrap() {
        let addr = Pubkey::from_str(a["address"].as_str().unwrap()).unwrap();
        let data = b64.decode(a["data"].as_str().unwrap()).unwrap();
        if data.len() == 8624 {
            let r: &Reserve = klend_interface::from_account_data::<Reserve>(&data).unwrap();
            reserves.push((addr, *r, ReserveInfo::from_reserve(addr, r)));
        } else if data.len() == 4664 {
            market = Some(*klend_interface::from_account_data::<LendingMarket>(&data).unwrap());
        }
    }
    let market = market.unwrap();
    let find = |k: &Pubkey| reserves.iter().find(|r| r.0 == *k).unwrap();
    let repay = find(&oinfo.borrow_reserves[0]);
    let withdraw = find(&oinfo.deposit_reserves[0]);
    let liquidator = Pubkey::new_from_array([7u8; 32]);
    let farms = |state: Pubkey| {
        if state == Pubkey::default() { None } else {
            Some(FarmsAccounts { obligation_farm_user_state: pda::farms_user_state(&state, &ob_addr).0, reserve_farm_state: state })
        }
    };
    let cf = farms(withdraw.1.farm_collateral);
    let df = farms(repay.1.farm_debt);
    let infos: Vec<ReserveInfo> = reserves.iter().map(|r| r.2.clone()).collect();
    let ixs = liquidate(
        liquidator, &repay.2, &withdraw.2, &oinfo, &infos,
        ata(&liquidator, &repay.1.liquidity.mint_pubkey, &repay.1.liquidity.token_program),
        ata(&liquidator, &withdraw.1.collateral.mint_pubkey, &TOKEN_PROGRAM_ID),
        ata(&liquidator, &withdraw.1.liquidity.mint_pubkey, &withdraw.1.liquidity.token_program),
        liquidity_amount, min_received, 0, cf.as_ref(), df.as_ref(),
    );
    // The program constrains every vault to the reserve's STORED field (handler_liquidate_...rs:315-340); legacy reserves
    // predate the [seed, reserve] PDA scheme `helpers::liquidate` derives, so the final instruction is rebuilt with the
    // official low-level builder from the stored fields, reusing the helper's remaining accounts (refresh order unchanged).
    let helper_liq = ixs.last().unwrap().clone();
    let stored = liquidate_obligation_and_redeem_reserve_collateral_v2(
        LiquidateObligationAndRedeemReserveCollateralV2Accounts {
            liquidator, obligation: ob_addr, lending_market: repay.1.lending_market,
            lending_market_authority: pda::lending_market_authority(&klend_interface::KLEND_PROGRAM_ID, &repay.1.lending_market).0,
            repay_reserve: repay.0, repay_reserve_liquidity_mint: repay.1.liquidity.mint_pubkey, repay_reserve_liquidity_supply: repay.1.liquidity.supply_vault,
            withdraw_reserve: withdraw.0, withdraw_reserve_liquidity_mint: withdraw.1.liquidity.mint_pubkey,
            withdraw_reserve_collateral_mint: withdraw.1.collateral.mint_pubkey, withdraw_reserve_collateral_supply: withdraw.1.collateral.supply_vault,
            withdraw_reserve_liquidity_supply: withdraw.1.liquidity.supply_vault, withdraw_reserve_liquidity_fee_receiver: withdraw.1.liquidity.fee_vault,
            user_source_liquidity: helper_liq.accounts[13].pubkey, user_destination_collateral: helper_liq.accounts[14].pubkey,
            user_destination_liquidity: helper_liq.accounts[15].pubkey,
            repay_liquidity_token_program: repay.1.liquidity.token_program, withdraw_liquidity_token_program: withdraw.1.liquidity.token_program,
            collateral_obligation_farm_user_state: cf.as_ref().map(|f| f.obligation_farm_user_state), collateral_reserve_farm_state: cf.as_ref().map(|f| f.reserve_farm_state),
            debt_obligation_farm_user_state: df.as_ref().map(|f| f.obligation_farm_user_state), debt_reserve_farm_state: df.as_ref().map(|f| f.reserve_farm_state),
        },
        liquidity_amount, min_received, 0, helper_liq.accounts[25..].to_vec(),
    );
    let mut ixs = ixs;
    *ixs.last_mut().unwrap() = stored;
    let ixjson = |ix: &solana_instruction::Instruction| serde_json::json!({
        "programId": ix.program_id.to_string(),
        "keys": ix.accounts.iter().map(|m| serde_json::json!({"pubkey": m.pubkey.to_string(), "isSigner": m.is_signer, "isWritable": m.is_writable})).collect::<Vec<_>>(),
        "dataHex": ix.data.iter().map(|b| format!("{:02x}", b)).collect::<String>(),
    });
    let ixj: Vec<serde_json::Value> = ixs.iter().map(|ix| serde_json::json!({
        "programId": ix.program_id.to_string(),
        "keys": ix.accounts.iter().map(|m| serde_json::json!({"pubkey": m.pubkey.to_string(), "isSigner": m.is_signer, "isWritable": m.is_writable})).collect::<Vec<_>>(),
        "dataHex": ix.data.iter().map(|b| format!("{:02x}", b)).collect::<String>(),
    })).collect();
    // Account offsets = 8 (Anchor discriminator) + offset_of! in the official zero-copy structs.
    let d = 8usize;
    let oc = core::mem::size_of::<ObligationCollateral>();
    let ol = core::mem::size_of::<ObligationLiquidity>();
    let offsets = serde_json::json!({
        "obligation": {
            "lastUpdateSlot": d + offset_of!(Obligation, last_update), "lendingMarket": d + offset_of!(Obligation, lending_market),
            "owner": d + offset_of!(Obligation, owner), "deposits": d + offset_of!(Obligation, deposits), "depositStride": oc,
            "depositedAmountInDeposit": offset_of!(ObligationCollateral, deposited_amount),
            "lowestReserveDepositLiquidationLtv": d + offset_of!(Obligation, lowest_reserve_deposit_liquidation_ltv),
            "borrows": d + offset_of!(Obligation, borrows), "borrowStride": ol,
            "cumulativeBorrowRateBsfInBorrow": offset_of!(ObligationLiquidity, cumulative_borrow_rate_bsf),
            "borrowedAmountSfInBorrow": offset_of!(ObligationLiquidity, borrowed_amount_sf),
            "elevationGroup": d + offset_of!(Obligation, elevation_group), "hasDebt": d + offset_of!(Obligation, has_debt),
            "referrer": d + offset_of!(Obligation, referrer), "highestBorrowFactorPct": d + offset_of!(Obligation, highest_borrow_factor_pct),
            "size": d + core::mem::size_of::<Obligation>(),
        },
        "market": {
            "emergencyMode": d + offset_of!(LendingMarket, emergency_mode),
            "closeFactorPct": d + offset_of!(LendingMarket, liquidation_max_debt_close_factor_pct),
            "insolvencyLtvPct": d + offset_of!(LendingMarket, insolvency_risk_unhealthy_ltv_pct),
            "minFullLiquidationValueThreshold": d + offset_of!(LendingMarket, min_full_liquidation_value_threshold),
            "maxLiquidatableDebtMarketValueAtOnce": d + offset_of!(LendingMarket, max_liquidatable_debt_market_value_at_once),
            "elevationGroups": d + offset_of!(LendingMarket, elevation_groups),
            "priceTriggeredLiquidationDisabled": d + offset_of!(LendingMarket, price_triggered_liquidation_disabled),
            "permissioningAuthority": d + offset_of!(LendingMarket, permissioning_authority),
            "minValueSkipLiquidationLtvChecks": d + offset_of!(LendingMarket, min_value_skip_liquidation_ltv_checks),
            "minValueSkipLiquidationBfChecks": d + offset_of!(LendingMarket, min_value_skip_liquidation_bf_checks),
            "size": d + core::mem::size_of::<LendingMarket>(),
        },
        "reserve": {
            "version": d + offset_of!(Reserve, version), "lastUpdate": d + offset_of!(Reserve, last_update),
            "lendingMarket": d + offset_of!(Reserve, lending_market), "farmCollateral": d + offset_of!(Reserve, farm_collateral),
            "farmDebt": d + offset_of!(Reserve, farm_debt), "liquidity": d + offset_of!(Reserve, liquidity),
            "collateral": d + offset_of!(Reserve, collateral), "config": d + offset_of!(Reserve, config),
            "size": d + core::mem::size_of::<Reserve>(),
        },
    });
    let res: Vec<serde_json::Value> = reserves.iter().map(|(a, r, i)| serde_json::json!({
        "address": a.to_string(), "mint": r.liquidity.mint_pubkey.to_string(), "supplyVault": r.liquidity.supply_vault.to_string(),
        "feeVault": r.liquidity.fee_vault.to_string(), "collateralMint": r.collateral.mint_pubkey.to_string(),
        "collateralSupplyVault": r.collateral.supply_vault.to_string(), "tokenProgram": r.liquidity.token_program.to_string(),
        "pyth": i.pyth_oracle.map(|k| k.to_string()), "switchboardPrice": i.switchboard_price_oracle.map(|k| k.to_string()),
        "switchboardTwap": i.switchboard_twap_oracle.map(|k| k.to_string()), "scope": i.scope_prices.map(|k| k.to_string()),
        "farmCollateral": r.farm_collateral.to_string(), "farmDebt": r.farm_debt.to_string(),
        "borrowFactorPct": r.config.borrow_factor_pct, "liquidationThresholdPct": r.config.liquidation_threshold_pct,
        "protocolTakeRatePct": r.config.protocol_take_rate_pct,
    })).collect();
    let out = serde_json::json!({
        "liquidator": liquidator.to_string(), "liquidityAmount": liquidity_amount.to_string(), "minReceivedLiquidityAmount": min_received.to_string(),
        "obligation": { "address": ob_addr.to_string(), "deposits": oinfo.deposit_reserves.iter().map(|k| k.to_string()).collect::<Vec<_>>(),
            "borrows": oinfo.borrow_reserves.iter().map(|k| k.to_string()).collect::<Vec<_>>(),
            "highestBorrowFactorPct": ob.highest_borrow_factor_pct, "lowestReserveDepositLiquidationLtv": ob.lowest_reserve_deposit_liquidation_ltv },
        "market": { "permissioningAuthority": market.permissioning_authority.to_string(), "minValueSkipLtv": market.min_value_skip_liquidation_ltv_checks.to_string(), "minValueSkipBf": market.min_value_skip_liquidation_bf_checks.to_string(), "closeFactorPct": market.liquidation_max_debt_close_factor_pct },
        "reserves": res, "offsets": offsets, "instructions": ixj, "helperPdaDerivedLiquidate": ixjson(&helper_liq),
    });
    println!("{}", serde_json::to_string_pretty(&out).unwrap());
}
