// W68 audit repro (offline, no key, no network): the gas context a keeper builds when "latest" / the newHeads header is
// a BIG block. HyperEVM prices small (1 s, 3M gas) and big (60 s, 30M gas) blocks in SEPARATE base-fee markets, but
// keeper_engine.gasContext and v3_fast_keeper.gasContextV3 take baseFeePerGas from whichever block is latest. The gas
// LIMIT is already clamped to the small block (smallBlockLimit); the base FEE is not.
//   node mev_bot/test/audit/w68_bigblock_basefee_repro.mjs [smallBaseGwei=5] [bigBaseGwei=0.1]
import { ethers } from "ethers";
import { loadConfig, feePlan, smallBlockLimit } from "../../keeper_engine.mjs";
import { gasContextV3 } from "../../v3/v3_fast_keeper.mjs";

const gwei = (g) => ethers.parseUnits(String(g), "gwei");
const SMALL_BASE = gwei(process.argv[2] ?? "5");
const BIG_BASE = gwei(process.argv[3] ?? "0.1");
const config = loadConfig({});
const bigHeader = {
  number: "0x32b0b34", timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000)),
  baseFeePerGas: ethers.toQuantity(BIG_BASE), gasLimit: ethers.toQuantity(30_000_000),
};
const calls = [];
// eth_gasPrice is the next SMALL block's base fee on HyperEVM; the keeper never asks while the header carries a base fee
const rpc = { call: async (m) => (calls.push(m), m === "eth_getBlockByNumber" ? bigHeader : ethers.toQuantity(SMALL_BASE)) };
const g = await gasContextV3(rpc, config);
const fees = feePlan({ baseFeeWei: g.baseFeeWei, priorityWei: gwei("0.5"), maxGasWei: gwei(config.maxGasGwei) });
const out = {
  rpcCalls: calls, gasLimitUsed: g.blockGasLimit.toString(), smallBlockLimit: smallBlockLimit(30_000_000n).toString(),
  baseFeeUsedGwei: Number(g.baseFeeWei) / 1e9, smallBlockBaseGwei: Number(SMALL_BASE) / 1e9,
  maxFeePerGasGwei: Number(fees.maxFeePerGas) / 1e9, includableInNextSmallBlock: fees.maxFeePerGas >= SMALL_BASE,
  baseFeeCostUnderstatedX: +(Number(SMALL_BASE) / Number(g.baseFeeWei)).toFixed(1),
};
console.log(JSON.stringify(out, null, 2));
