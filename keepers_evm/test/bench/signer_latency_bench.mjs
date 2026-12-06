// Offline signer latency bench (W68 fast-recover): warmed p50 / p99 of the signer hot path. Test key only, no network.
//   node keepers_evm/test/bench/signer_latency_bench.mjs [path/to/evm_live_signer.mjs] [iterations]
// Pass an older copy (e.g. `git show <sha>:keepers_evm/evm_live_signer.mjs > old.mjs`) to compare before / after.
import crypto from "node:crypto";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const modPath = path.resolve(process.argv[2] ?? path.join(here, "..", "..", "evm_live_signer.mjs"));
const iters = Math.max(300, Number(process.argv[3]) || 400);
const S = await import(pathToFileURL(modPath).href);

const signer = S.createSigner(`0x${crypto.createHash("sha256").update("apex-bench-only").digest("hex")}`);
const digests = Array.from({ length: 64 }, (_, i) => new Uint8Array(crypto.createHash("sha256").update(`d${i}`).digest()));
const sigs = digests.map((d) => signer.signDigest(d));
const tx = { chainId: 1, nonce: 0, maxPriorityFeePerGas: 1_500_000_000n, maxFeePerGas: 42_000_000_000n, gasLimit: 320_000n,
  to: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", value: 0n, data: `0x${"ab".repeat(196)}` };
const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_sendBundle", params: [{ txs: [`0x${"cd".repeat(300)}`], blockNumber: "0x1234", revertingTxHashes: [] }] });
const raw = signer.signEip1559(tx).rawTx;

function measure(name, fn) {
  for (let i = 0; i < 60; i++) fn(i);
  const t = [];
  for (let i = 0; i < iters; i++) {
    const a = process.hrtime.bigint();
    fn(i);
    t.push(Number(process.hrtime.bigint() - a) / 1e6);
  }
  t.sort((a, b) => a - b);
  const q = (p) => t[Math.min(t.length - 1, Math.floor(p * t.length))].toFixed(3);
  console.log(`| ${name} | ${q(0.5)} | ${q(0.99)} |`);
}

console.log(`${path.basename(modPath)}, ${iters} warmed iterations, node ${process.version}\n| path | p50 ms | p99 ms |\n|---|---|---|`);
measure("recoverAddress", (i) => S.recoverAddress(digests[i % 64], sigs[i % 64]));
measure("signDigest (sign + self-verify)", (i) => signer.signDigest(digests[i % 64]));
measure("signEip1559 end-to-end", (i) => signer.signEip1559({ ...tx, nonce: i }));
measure("relay auth (flashbotsSignatureHeader)", (i) => S.flashbotsSignatureHeader(signer, `${body}${i}`));
measure("parseSignedEip1559", () => S.parseSignedEip1559(raw));
