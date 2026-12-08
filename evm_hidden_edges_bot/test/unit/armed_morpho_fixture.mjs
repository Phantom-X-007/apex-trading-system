/**
 * Shared offline 2-provider scan + signer fixture for armed `runCycle` tests (`wave58_live_signer`, `w69_realized_profit_status`, `w69_status_truth`), and the signer-quorum probe (`signerQuorumEnforced`).
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { openEvmLiveSession } from "../../../keepers_evm/evm_live_signer.mjs";
import { GWEI, RPC_URL, RPC_URL_B, headHashOf, word } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { ABI as EULER_ABI } from "../../euler_evc_scanner.mjs";
import { ABI as MORPHO_ABI, SECONDS_PER_YEAR } from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, WAD, abiDecode, abiEncode, defineFn, makeFailoverRpc, toQuantity } from "../../rpc_and_safety.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
export const FIXTURE_MARKET = `0x${"ab".repeat(32)}`;
export const FIXTURE_PRELIQ = `0x${"cc".repeat(20)}`;
export const FIXTURE_ORACLE = A(0x0c10c1);
export const FIXTURE_ORACLE_PRICE = 10n ** 36n;
const LOAN = A(0x10);
const COLL = A(0x30);
const IRM = A(0x1e1);
const MORPHO = A(0xb10);
const EVC = A(0xec0);
const VAULT = `0x${"ee".repeat(20)}`;
const ECOLL = A(0xa1);
const OWNER = `0x${"12ab".repeat(10)}`;
const FOREIGN_LIQ_OWNER = `0x${"99".repeat(20)}`;
const E6 = 1_000_000n;

const MC3 = Object.fromEntries([
  ["getChainId", defineFn("getChainId()", [], ["uint256"])],
  ["getBlockNumber", defineFn("getBlockNumber()", [], ["uint256"])],
  ["getCurrentBlockTimestamp", defineFn("getCurrentBlockTimestamp()", [], ["uint256"])],
  ["getBasefee", defineFn("getBasefee()", [], ["uint256"])],
].map(([k, f]) => [f.selector.toLowerCase(), k]));
const M_SEL = Object.fromEntries(Object.entries(MORPHO_ABI).map(([k, f]) => [f.selector.toLowerCase(), [k, f]]));
const E_SEL = Object.fromEntries(Object.entries(EULER_ABI).map(([k, f]) => [f.selector.toLowerCase(), [k, f]]));

export const withSampleOracle = (inner) => (call) => {
  if (String(call.to).toLowerCase() === FIXTURE_ORACLE) return { result: `0x${word(FIXTURE_ORACLE_PRICE)}` };
  return inner ? inner(call) : null;
};

export function armedScanFixture(dir, { headNumber = 24_000_000n, nowMs = 1_800_000_000_000, baseFeeWei = 10n * GWEI } = {}) {
  const targetsFile = path.join(dir, "morpho_targets.json");
  fs.writeFileSync(targetsFile, JSON.stringify({
    chainId: 1, morphoBlue: MORPHO,
    targets: [{ marketId: FIXTURE_MARKET, borrower: A(0x1), preLiquidation: FIXTURE_PRELIQ, loanPriceUsd: "1" }],
  }));
  const tsS = BigInt(Math.floor(nowMs / 1000));
  const hash = headHashOf(headNumber);
  const env = {
    HIDDEN_EDGES_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`,
    FIREPIT_ENABLED: "0",
    MORPHO_ENABLED: "1",
    MORPHO_RPC_URLS: "https://m1.live.invalid,https://m2.live.invalid",
    MORPHO_BLUE: MORPHO,
    MORPHO_TARGETS_FILE: targetsFile,
    MORPHO_NATIVE_PRICE_USD: "3000",
    MORPHO_DISCOVERY_BLOCKS: "0",
    EULER_ENABLED: "1",
    EULER_RPC_URLS: "https://e1.live.invalid,https://e2.live.invalid",
    EULER_EVC: EVC,
    EULER_VAULTS: VAULT,
    EULER_OWNERS: OWNER,
    EULER_LIQUIDATOR_OWNER: FOREIGN_LIQ_OWNER,
  };
  const answerCall = (target, cd) => {
    const sel = cd.slice(0, 10).toLowerCase();
    if (target.toLowerCase() === MULTICALL3_ADDRESS && MC3[sel]) {
      const k = MC3[sel];
      const v = k === "getChainId" ? 1n : k === "getBlockNumber" ? headNumber : k === "getCurrentBlockTimestamp" ? tsS : baseFeeWei;
      return [true, abiEncode(["uint256"], [v])];
    }
    const mHit = M_SEL[sel];
    if (mHit) {
      const [name, fn] = mHit;
      const out = (vals) => [true, abiEncode(fn.outTypes, vals)];
      if (name === "market") return out([1_000_000n * E6, 0n, 950_000n * E6, 950_000n * E6 * E6, tsS, 0n]);
      if (name === "idToMarketParams") return out([LOAN, COLL, FIXTURE_ORACLE, IRM, 915n * 10n ** 15n]);
      if (name === "preLiquidationParams") return out([860n * 10n ** 15n, 200n * 10n ** 15n, WAD, 1_002n * 10n ** 15n, 1_040n * 10n ** 15n, FIXTURE_ORACLE]);
      if (name === "position") return out([0n, 880_000n * E6 * E6, 1_000_000n * E6]);
      if (name === "isAuthorized") return out([true]);
      if (name === "rateAtTarget") return out([(40n * 10n ** 15n) / SECONDS_PER_YEAR]);
      if (name === "oraclePrice") return out([FIXTURE_ORACLE_PRICE]);
      if (name === "decimals") return out([6n]);
    }
    const eHit = E_SEL[sel];
    if (eHit) {
      const [name, fn] = eHit;
      const out = (vals) => [true, abiEncode(fn.outTypes, vals)];
      const args = fn.inTypes.length ? abiDecode(fn.inTypes, `0x${cd.slice(10)}`) : [];
      if (name === "getControllers") return out([String(args[0]).toLowerCase() === OWNER ? [VAULT] : []]);
      if (name === "accountLiquidityFull") return out([[ECOLL], [91_800n * WAD], 100_000n * WAD]);
      if (name === "lastStatusCheck") return out([tsS - 600n]);
      if (name === "maxLiquidationDiscount") return out([1_500n]);
      if (name === "coolOffTime") return out([60n]);
      if (name === "ltvLiquidation") return out([8_500n]);
    }
    return [false, "0x"];
  };
  const node = (name) => ({
    redacted: name,
    async call(method, params = []) {
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_getBlockByNumber") return { number: toQuantity(headNumber), hash, timestamp: toQuantity(tsS), baseFeePerGas: toQuantity(baseFeeWei) };
      if (method === "eth_gasPrice") return toQuantity(baseFeeWei + GWEI);
      if (method === "eth_call") {
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([t, , cd]) => answerCall(t, cd))]);
      }
      throw new Error(`unexpected ${method}`);
    },
  });
  const rpcFor = (_name, scfg) => (!scfg?.enabled || !scfg.rpcUrls?.length ? null : makeFailoverRpc(scfg.rpcUrls, { expectChainId: scfg.chainId, clientFactory: (u) => node(u) }));
  return { env, rpcFor };
}

/**
 * Whether the shared signer enforces keepers_evm #827's signer quorum (`deps.quorumProviders`): with it, 0 is refused
 * before anything opens; without it the option is ignored and an empty session opens (closed here). Tests whose
 * expectations change once the quorum is enforced branch on this, so they hold both before and after #827 lands.
 */
export async function signerQuorumEnforced() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-he-q827-"));
  try {
    const session = await openEvmLiveSession({ config: { chains: new Map() }, stateDir: path.join(dir, "state"), deps: { quorumProviders: 0, haltFiles: [], lockDir: path.join(dir, "locks") } });
    session?.close?.();
    return false;
  } catch (err) {
    return /quorumProviders/.test(String(err?.message));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
