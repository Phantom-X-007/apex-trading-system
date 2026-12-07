/**
 * W69 test fixture (not a test file): ProfitSwept logs hand-encoded the way ApexAtomicFlashExecutorV3._settle emits
 * them, and a helper that mines a transaction on the live_harness mock chain with such a log in its receipt.
 */
import { keccak256Hex, utf8Bytes } from "../../evm_live_signer.mjs";

export const PROFIT_SWEPT_TOPIC0 = keccak256Hex(utf8Bytes("ProfitSwept(bytes32,address,uint256,address)"));
const word = (n) => BigInt(n).toString(16).padStart(64, "0");
/** An indexed address topic: the 20 bytes right-aligned in a 32-byte word. */
export const addressTopic = (a) => `0x${String(a).toLowerCase().slice(2).padStart(64, "0")}`;
/** A Solidity short string literal as bytes32 ("BATCH_STEPS"): left-aligned, zero padded on the right. */
export const pathWord = (name) => `0x${Buffer.from(name, "utf8").toString("hex").padEnd(64, "0")}`;

export function profitSweptLog({ executor, token, profit, treasury, path = "BATCH_STEPS", txHash = null }) {
  return {
    address: executor, topics: [PROFIT_SWEPT_TOPIC0, pathWord(path), addressTopic(token), addressTopic(treasury)], data: `0x${word(profit)}`,
    ...(txHash ? { transactionHash: String(txHash).toLowerCase() } : {}),
  };
}

/**
 * Mine `hash` on a live_harness mock chain as a call to its executor whose receipt carries one ProfitSwept log (after
 * `extraLogs`). `logs` replaces the whole list. Returns the receipt (the mock keeps the same object).
 */
export function mineSwept(mock, hash, { token, profit, path, status = 1, gasUsed = 210_000n, effectiveGasPrice = 12_000_000_000n, extraLogs = [], logs = null } = {}) {
  mock.mine(hash, status, gasUsed, effectiveGasPrice);
  const rc = mock.state.receipts.get(hash.toLowerCase());
  rc.to = mock.state.executor;
  rc.logs = logs ?? [...extraLogs, profitSweptLog({ executor: mock.state.executor, token, profit, treasury: mock.state.treasury, path, txHash: hash })];
  return rc;
}
