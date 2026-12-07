/**
 * Shared 2-provider quorum + Multicall3 header-attestation adapter for legacy unit-test mocks (not a test file).
 */
import { decodeAggregate3Calls, encodeAggregate3Result, hexWords, MC3, MULTICALL3, quantity } from "../../../tests/node/live_input_attack_sim.mjs";
import { FLUID_VAULT_REGISTRY } from "../../fluid_live_discovery.mjs";
import { LIVE_FEED_SELECTORS } from "../../univ4_hook_live_feed.mjs";
import { padAddress } from "../../rpc_safety.mjs";

export function asQuorumRpc(rpcOrFactory, {
  chainId = 1,
  blockNumber = 0x10n,
  blockHash = `0x${"ab".repeat(32)}`,
  timestampS = 1_800_000_000n,
  baseFeeWei = 1n,
  poolManager = FLUID_VAULT_REGISTRY[1].manager,
  answerPoolManager = false,
} = {}) {
  const bases = [0, 1].map((idx) => (typeof rpcOrFactory === "function" ? rpcOrFactory(idx) : rpcOrFactory));
  const providers = bases.map((base, idx) => {
    let lastChainHex = quantity(chainId);
    let lastBlock = {
      number: quantity(blockNumber),
      hash: blockHash,
      timestamp: quantity(timestampS),
      baseFeePerGas: quantity(baseFeeWei),
    };
    return {
      redacted: `https://rpc-${idx}.example.invalid`,
      async call(method, params = []) {
        if (method === "eth_chainId") {
          const res = typeof base?.call === "function" ? await base.call("eth_chainId", params) : quantity(chainId);
          lastChainHex = res;
          return res;
        }
        if (method === "eth_getBlockByNumber") {
          const res = typeof base?.call === "function" ? await base.call("eth_getBlockByNumber", params) : lastBlock;
          if (params[0] === "latest" && res) lastBlock = res;
          return res;
        }
        if (method === "eth_call") {
          const [tx, blockTag] = params;
          const subcalls = decodeAggregate3Calls(tx.data);
          const hasGasPrice = tx?.gasPrice !== undefined || tx?.maxFeePerGas !== undefined;
          const hdrMap = {
            [MC3.getChainId]: () => hexWords(BigInt(lastChainHex)),
            [MC3.getBlockNumber]: () => hexWords(BigInt(lastBlock.number)),
            [MC3.getCurrentBlockTimestamp]: () => hexWords(BigInt(lastBlock.timestamp)),
            [MC3.getBasefee]: () => hexWords(hasGasPrice ? BigInt(lastBlock.baseFeePerGas) : 0n),
          };
          let cursor = 0;
          const hdrRows = [];
          while (cursor < subcalls.length && subcalls[cursor].target === MULTICALL3 && hdrMap[subcalls[cursor].callData]) {
            hdrRows.push({ success: true, returnData: hdrMap[subcalls[cursor].callData]() });
            cursor += 1;
          }
          let rest = subcalls.slice(cursor);
          const prefixRows = [];
          if (answerPoolManager && rest[0]?.callData === LIVE_FEED_SELECTORS.poolManager) {
            prefixRows.push({ success: true, returnData: `0x${padAddress(poolManager)}` });
            rest = rest.slice(1);
          }
          const bodyRows = rest.length === 0 ? [] : await base.multicall3(rest, { blockTag });
          return encodeAggregate3Result([
            ...hdrRows,
            ...prefixRows,
            ...bodyRows.map((r) => ({ success: Boolean(r?.success), returnData: r?.returnData ?? "0x" })),
          ]);
        }
        if (typeof base?.call === "function") return base.call(method, params);
        throw new Error(`unexpected mock method ${method}`);
      },
    };
  });
  const p0 = bases[0];
  return {
    providers,
    redacted: providers[0].redacted,
    redactedUrls: providers.map((p) => p.redacted),
    call: (...args) => providers[0].call(...args),
    multicall3: typeof p0?.multicall3 === "function" ? (...args) => p0.multicall3(...args) : undefined,
    getLatestBlockSummary: typeof p0?.getLatestBlockSummary === "function"
      ? (...args) => p0.getLatestBlockSummary(...args)
      : async () => ({
          blockNumber: BigInt(blockNumber),
          blockHash,
          timestampS: BigInt(timestampS),
          timestampMs: BigInt(timestampS) * 1000n,
          baseFeePerGasWei: BigInt(baseFeeWei),
        }),
  };
}
