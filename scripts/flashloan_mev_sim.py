"""APEX Wave 24.0 — On-Chain Flashloan & MEV Live Pre-Flight Simulator (Strictly Dry-Run).

Reads live HyperEVM (Chain ID 999) V3/Algebra pool states via `eth_call`, live Base/Arbitrum/Solana
DEX spreads, and HyperCore Spot/Perp mids; computes exact optimal 0-bp flashloan borrow sizes (`x*`),
evaluates every candidate against all 8 hard adversarial gates (`flashloan_safety_verifier`), and
writes an auditable pre-flight execution manifest to `state/paper/onchain_mev/preflight_manifest.json`.

Constitutional Guard:
  - `LIVE_BROADCAST = False`, `LIVE_ORDER_CAPABLE = False`, ZERO private keys or transaction signing.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import fsutil
from apex.fund.onchain_mev_scanner import dumps_strict_json, run_onchain_mev_scan

LIVE_BROADCAST: bool = False
LIVE_ORDER_CAPABLE: bool = False


def main() -> int:
    res = run_onchain_mev_scan(ROOT, write=True, live=False)
    chain = res["hyperevm_chain"]
    cnt = res["counts"]

    print("================================================================================")
    print("APEX ON-CHAIN FLASHLOAN & MEV PRE-FLIGHT SIMULATOR (DRY_RUN · ZERO BROADCAST)")
    print("================================================================================")
    print(
        f"As of: {res['as_of_utc']} | HyperEVM #{chain['block_number']} | "
        f"Gas: {chain['gas_gwei']} gwei (~${chain['est_atomic_tx_gas_usd']}/atomic tx) | "
        f"HYPE: ${chain['hype_usd']}"
    )
    print(
        f"Pools Scanned: HyperEVM={cnt['hyperevm_pools_scanned']} "
        f"Base={cnt['base_pools_scanned']} Arb={cnt['arbitrum_pools_scanned']} "
        f"Solana={cnt['solana_pools_scanned']} | "
        f"Executable Atomic Now={cnt['executable_atomic_now']} | "
        f"HEVM<->Core Now={cnt['executable_hevm_core_now']} | "
        f"Instant Est Net=${cnt['instant_est_net_profit_usd']:.2f}"
    )

    print("\n--- Direct HyperEVM eth_call V3/Algebra Pair Spreads ---")
    for sp in chain.get("rpc_pair_spreads") or []:
        print(
            f"  {sp['pair']:12s} {sp['buy_pool']:20s} -> {sp['sell_pool']:20s} | "
            f"spread={sp['onchain_spread_bp']:6.2f}bp fees={sp['combined_fee_bp']:5.2f}bp "
            f"exec_now={sp['executable_now']}"
        )

    print("\n--- Top Zero-Capital Atomic Flashloan Opportunities ---")
    for o in (res.get("top_atomic_opportunities") or [])[:10]:
        flag = "EXEC_NOW" if o["executable_now"] else "WATCH   "
        print(
            f"  [{flag}] {o['chain'].upper():8s} {o['symbol']:6s} "
            f"{o['buy_dex']}->{o['sell_dex']:10s} | "
            f"gross={o['gross_spread_bp']:6.1f}bp fee={o['total_fee_bp']:4.1f}bp | "
            f"borrow=${o['optimal_borrow_usd']:9,.0f} net=${o['net_profit_usd']:7.2f} | "
            f"8-gate={o['safety_gates_passed']}/{o['safety_gates_total']} ({o['safety_verdict']})"
        )

    print("\n--- HyperEVM AMM vs HyperCore L1 Orderbook Dislocations ---")
    for o in (res.get("hyperevm_vs_hypercore_arbs") or [])[:6]:
        flag = "EXEC_NOW" if o["executable_now"] else "WATCH   "
        print(
            f"  [{flag}] {o['symbol']:5s} ({o['dex']:10s}) EVM=${o['evm_px']} vs Core=${o['core_px']} | "
            f"gross={o['gross_spread_bp']:5.1f}bp cost={o['total_cost_bp']:4.1f}bp "
            f"net={o['net_edge_bp']:+5.1f}bp est=${o['net_profit_usd']:+.2f}"
        )

    print("\n--- Zero-Capital DeFi Flash-Liquidation / OEV Keeper Economics ($100k Bench) ---")
    for r in res.get("defi_liquidation_oev_radar") or []:
        print(
            f"  {r['display_name']:28s} bonus={r['liquidation_bonus_bp']:5.0f}bp "
            f"gas=${r['avg_gas_usd']:<5.2f} bench_net=${r['benchmark_100k_net_profit_usd']:7,.2f} "
            f"regime={r['live_cascade_regime']}"
        )

    manifest = {
        "schema_version": "APEX_FLASHLOAN_PREFLIGHT_MANIFEST_V1",
        "live_broadcast": LIVE_BROADCAST,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "as_of_utc": res["as_of_utc"],
        "contract_source": "contracts/ApexAtomicFlashExecutor.sol",
        "target_chains": [
            {"chain": "hyperevm", "chain_id": 999, "rpc": chain["rpc_url"], "primary_lender": "Morpho Blue (0 bp)", "secondary_lender": "HyperLend Aave V3 (5 bp)", "gas_est_usd": chain["est_atomic_tx_gas_usd"]},
            {"chain": "solana", "primary_lender": "Kamino Lend (0 bp)", "bundle_relay": "Jito Atomic Bundle ($0 revert burn)", "gas_est_usd": 0.01},
            {"chain": "base", "chain_id": 8453, "primary_lender": "Morpho Blue / Uniswap V4 (0 bp)", "gas_est_usd": 0.05},
        ],
        "counts": cnt,
        "top_executable_atomic": [o for o in (res.get("top_atomic_opportunities") or []) if o["executable_now"]][:8],
        "payload_sha256_16": res["payload_sha256_16"],
    }
    mp = ROOT / "state" / "paper" / "onchain_mev" / "preflight_manifest.json"
    mp.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_durable(mp, dumps_strict_json(manifest, indent=2) + "\n")
    print(f"\nManifest saved: {mp} (sha16={res['payload_sha256_16']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
