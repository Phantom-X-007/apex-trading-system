// Re-verify keepers_evm/targets/svr_feeds_ethereum.json on chain (read-only eth_call / eth_getCode / eth_blockNumber).
// Usage: node keepers_evm/test/tools/verify_svr_feeds.mjs <ethRpcUrlA> <ethRpcUrlB>   (two different providers)
// Exit 0 only when every row passes every provenance check on both providers at each provider's head block.
import fs from "node:fs";
import { SVR_FEED_TABLE_FILE } from "../../svr_mevshare_listener.mjs";

const urls = process.argv.slice(2);
if (urls.length !== 2 || new URL(urls[0]).host === new URL(urls[1]).host) {
  console.error("usage: verify_svr_feeds.mjs <rpcA> <rpcB> (two distinct hosts)");
  process.exit(2);
}
const doc = JSON.parse(fs.readFileSync(SVR_FEED_TABLE_FILE, "utf8"));
let id = 1;
async function rpc(url, method, params) {
  const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: id++, method, params }) });
  const j = await r.json();
  if (j.error) throw new Error(`${method}: ${JSON.stringify(j.error)}`);
  return j.result;
}
const str = (h) => {
  const b = Buffer.from(h.slice(2), "hex");
  return b.subarray(64, 64 + Number(BigInt(`0x${b.subarray(32, 64).toString("hex")}`))).toString("utf8");
};
const addr = (h) => `0x${h.slice(-40)}`;
let bad = 0;
for (const url of urls) {
  const host = new URL(url).host;
  if (await rpc(url, "eth_chainId", []) !== "0x1") throw new Error(`${host}: not chain 1`);
  const blk = await rpc(url, "eth_blockNumber", []);
  const call = (to, data) => rpc(url, "eth_call", [{ to, data }, blk]);
  for (const f of doc.feeds) {
    const got = {
      code: (await rpc(url, "eth_getCode", [f.aggregator, blk])).length > 2,
      typeAndVersion: str(await call(f.aggregator, "0x181f5a77")),
      description: str(await call(f.aggregator, "0x7284e416")),
      decimals: Number.parseInt(await call(f.aggregator, "0x313ce567"), 16),
      proxy: addr(await call(f.proxy, "0x245a7bfc")),
      secondaryProxy: addr(await call(f.secondaryProxy, "0x245a7bfc")),
    };
    const ok = got.code && got.typeAndVersion === "DualAggregator 1.0.0" && got.description === f.name
      && got.decimals === f.decimals && got.proxy === f.aggregator && got.secondaryProxy === f.aggregator;
    if (!ok) bad++;
    console.log(`${ok ? "OK " : "BAD"} ${host} @${Number.parseInt(blk, 16)} ${f.path} ${ok ? "" : JSON.stringify(got)}`);
  }
}
console.log(bad ? `${bad} failing checks` : `all ${doc.feeds.length} rows verified on 2 providers`);
process.exit(bad ? 1 : 0);
