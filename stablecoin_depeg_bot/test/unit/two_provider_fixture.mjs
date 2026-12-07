/**
 * W69 attack matrix (test helper, not a test file): what an armed stablecoin_depeg_bot fixture now needs.
 *   - twoSignerHosts(chainId): the chain's signer read URLs on two DISTINCT providers (the armed preflight refuses one,
 *     ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS); both hosts are served by the same live_harness mock;
 *   - scanBlockAt(mock): the scan block a scanner plan carries (scanBlockNumber + scanBlockHash), the mock's own head, so
 *     signerHeadGate can prove it canonical on both mock providers.
 */
import { RPC_URL, RPC_URL_B, headHashOf } from "../../../keepers_evm/test/unit/live_harness.mjs";

export const twoSignerHosts = (chainId = 1) => ({ [`STABLE_DEPEG_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}` });

export const scanBlockAt = (mock) => ({ scanBlockNumber: mock.state.headNumber, scanBlockHash: mock.state.headHash ?? headHashOf(mock.state.headNumber) });

/**
 * `live` (openDepegLive) whose execute() stamps every plan with the mock's head as its scan block: for runCycle tests that
 * drive an armed session with `sample: true` rows, which are offline fixtures read at no block (the armed boundary
 * refuses them as SCAN_SIGNER_HEAD_UNBOUND, and main() never runs armed on samples).
 */
export const stampScanBlock = (live, mock) => ({ ...live, execute: (args) => live.execute({ ...args, plans: args.plans.map((p) => ({ ...p, ...scanBlockAt(mock) })) }) });
