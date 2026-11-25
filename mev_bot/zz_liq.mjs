import { ethers } from "ethers";
import { makeRpc } from "./hyperevm_common.mjs";
const rpc = makeRpc("https://rpc.hyperliquid.xyz/evm", { retries: 10 });
const pool = new ethers.Interface(["function getReserveData(address) view returns ((uint256,uint128,uint128,uint128,uint128,uint128,uint40,uint16,address,address,address,address,uint128,uint128,uint128))"]);
const erc = new ethers.Interface(["function balanceOf(address) view returns (uint256)", "function totalSupply() view returns (uint256)"]);
const c = async (to, i, f, a) => i.decodeFunctionResult(f, await rpc.call("eth_call", [{ to, data: i.encodeFunctionData(f, a) }, "latest"]));
for (const [sym, a, dec] of [["UETH","0xBe6727B535545C67d5cAa73dEa54865B92CF7907",18],["UBTC","0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463",8],["WHYPE","0x5555555555555555555555555555555555555555",18]]) {
  const [r] = await c("0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b", pool, "getReserveData", [a]);
  const [idle] = await c(a, erc, "balanceOf", [r[8]]);
  const [debt] = await c(r[10], erc, "totalSupply", []);
  console.log(sym, "idle(flash-loanable)", ethers.formatUnits(idle, dec), "variableDebt", ethers.formatUnits(debt, dec), "utilization", (Number(debt) / (Number(debt) + Number(idle)) * 100).toFixed(1) + "%");
}
