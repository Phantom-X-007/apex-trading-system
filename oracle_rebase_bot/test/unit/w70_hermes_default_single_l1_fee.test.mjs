// W70 (Lane B): profit-audit fixes for oracle_rebase_bot.
//   A  the shipped env.example planned nothing: hyperliquid_allmids with no URL meant no Hermes witness, so every cycle
//      ended HEAD_LIVENESS_UNPROVEN. It now ships pyth_hermes on the public Hermes endpoint with repo-verified feed ids.
//   B  the rollup L1 data fee was charged twice: once by the bot (evidence-gate veto, profit cap, a net-of-fee V3
//      profitToWei) and again by the shared signer, which reads the fee itself (keepers_evm/evm_live_signer.mjs,
//      l1FeeModelOf / readOpStackFee). The signer is now the only place that charges it.
// Offline: mock EVM / mock sequencer only. No key, no network, nothing signed for a real chain, no Hermes connection.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { PYTH_MAINNET_FEED_IDS, oracleLagConfigFromEnv, sampleOracleLagInputs } from "../../oracle_lag_watcher.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import { buildConfig, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BOT = path.resolve(HERE, "../..");
const REPO = path.resolve(BOT, "..");
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const GWEI = 1_000_000_000n;
const ETH = 10n ** 18n;
const NOW_MS = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW_MS, ...o });

/** KEY=VALUE lines of a dotenv file (comments and blank lines skipped). */
function parseDotenv(text) {
  const out = {};
  for (const line of text.split(/\r?\n/)) {
    const m = /^([A-Z0-9_]+)=(.*)$/.exec(line);
    if (m) out[m[1]] = m[2];
  }
  return out;
}
const ENV_EXAMPLE = parseDotenv(fs.readFileSync(path.join(BOT, "env.example"), "utf8"));

/** The repo's own record of the public Pyth feed ids (apex/live_public_feeds.py PYTH_FEED_IDS), symbol -> 64 hex. */
function repoPythFeedIds() {
  const py = fs.readFileSync(path.join(REPO, "apex", "live_public_feeds.py"), "utf8");
  const block = /PYTH_FEED_IDS = \{([^}]*)\}/.exec(py);
  assert.ok(block, "apex/live_public_feeds.py must keep PYTH_FEED_IDS");
  return Object.fromEntries([...block[1].matchAll(/"([A-Z]+)":\s*"([0-9a-f]{64})"/g)].map((m) => [m[1], m[2]]));
}

describe("A: env.example ships a Hermes head witness (still DISARMED)", () => {
  it("pyth_hermes on the public endpoint, built-in feed ids equal to the repo's verified Pyth ids, every sample asset covered", () => {
    assert.equal(ENV_EXAMPLE.ORACLE_REBASE_LIVE_ARMED, "0", "ships disarmed");
    assert.equal(ENV_EXAMPLE.ORACLE_LAG_WS_PROTOCOL, "pyth_hermes");
    assert.equal(ENV_EXAMPLE.ORACLE_LAG_WS_URL, "wss://hermes.pyth.network/ws");
    assert.equal(ENV_EXAMPLE.ORACLE_LAG_WS_PRICE_SYMBOLS, "ETH,BTC,HYPE");
    assert.equal(ENV_EXAMPLE.ORACLE_LAG_WS_PRICE_IDS_JSON, "{}");
    assert.doesNotMatch(fs.readFileSync(path.join(BOT, "env.example"), "utf8"), /[0-9a-fA-F]{64}/, "no key-shaped hex in an env file");
    const verified = repoPythFeedIds();
    assert.ok(Object.keys(PYTH_MAINNET_FEED_IDS).length > 0);
    for (const [sym, id] of Object.entries(PYTH_MAINNET_FEED_IDS)) {
      assert.equal(id, verified[sym], `${sym}: the built-in id must be the repo's recorded Pyth id, never a guess`);
    }
    const shipped = new Set(Object.values(oracleLagConfigFromEnv(ENV_EXAMPLE).wsPriceIds));
    for (const input of sampleOracleLagInputs(NOW_MS)) assert.ok(shipped.has(input.asset), `oracle-lag asset ${input.asset} needs a Hermes feed`);
  });

  it("the shipped values pass the scanner's own config validation; the validation itself is unchanged", () => {
    const cfg = oracleLagConfigFromEnv(ENV_EXAMPLE);
    assert.equal(cfg.wsProtocol, "pyth_hermes");
    assert.equal(cfg.wsUrl, "wss://hermes.pyth.network/ws");
    assert.deepEqual(cfg.wsPriceIds, { [PYTH_MAINNET_FEED_IDS.ETH]: "ETH", [PYTH_MAINNET_FEED_IDS.BTC]: "BTC", [PYTH_MAINNET_FEED_IDS.HYPE]: "HYPE" });
    const dir = tempDir();
    try {
      assert.equal(buildConfig({ ...ENV_EXAMPLE }, { stateDir: path.join(dir, "s") }).oracleLag.wsProtocol, "pyth_hermes");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
    const { ETH: id1, BTC: id2 } = PYTH_MAINNET_FEED_IDS;
    const bad = (over) => () => oracleLagConfigFromEnv({ ...ENV_EXAMPLE, ...over });
    const jsonOnly = (ids) => bad({ ORACLE_LAG_WS_PRICE_SYMBOLS: "", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify(ids) });
    assert.throws(jsonOnly({ [id1]: "ETH", [id2]: "eth" }), /BAD_CONFIG.*more than one price id to symbol/);
    assert.throws(jsonOnly({ [id1]: "ETH", [`0x${id1.toUpperCase()}`]: "OTHER" }), /BAD_CONFIG.*more than once/);
    assert.throws(jsonOnly({ [id1.slice(2)]: "ETH" }), /BAD_CONFIG/);
    // the symbol list goes through the same checks: duplicate symbols, ids already given, symbols with no built-in id
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_SYMBOLS: "ETH,eth" }), /BAD_CONFIG.*more than once/);
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [id2]: "XBT" }) }), /BAD_CONFIG.*more than once/);
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${"a".repeat(64)}`]: "ETH" }) }), /BAD_CONFIG.*more than one price id to symbol ETH/);
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_SYMBOLS: "ETH,DOGE" }), /BAD_CONFIG.*no built-in Pyth id for DOGE/);
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_SYMBOLS: "constructor" }), /BAD_CONFIG.*no built-in Pyth id/);
    assert.throws(bad({ ORACLE_LAG_WS_URL: "" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_URL/);
    assert.throws(bad({ ORACLE_LAG_WS_PRICE_SYMBOLS: "" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_PRICE_IDS_JSON/);
    assert.deepEqual(Object.values(oracleLagConfigFromEnv({ ...ENV_EXAMPLE, ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${"a".repeat(64)}`]: "SOLX" }) }).wsPriceIds).sort(), ["BTC", "ETH", "HYPE", "SOLX"], "both lists merge");
    assert.throws(bad({ ORACLE_LAG_WS_URL: "ws://hermes.pyth.network/ws" }), /BAD_CONFIG/, "plain ws:// off loopback stays refused");
  });
});

describe("B: the rollup L1 data fee is charged once, by the signer", () => {
  const plan = { kind: "LST_REBASE_ARB_PLAN", opportunityId: "base-x", chain: "base", chainId: 8453, grossProfitUsdMicro: 200_000_000n, totalCostUsdMicro: 1_000_000n, netProfitUsdMicro: 199_000_000n, optimalFlashLoanUsdMicro: 250_000_000n };
  const cand = { scanner: "rebase_arb", chainId: 8453, plan };
  const l2 = (over = {}) => ({ chainId: 8453, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 60_000_000_000_000_000n, nativeUsdMicro: 3_000_000_000n, minNetProfitUsdMicro: 50_000_000n, ...over });
  const gate = (evidence) => R.applyOracleRebaseEvidenceGates({ candidates: [cand], scans: [{ scanner: "rebase_arb", chainId: 8453, plans: [plan] }], evidence });

  it("the evidence gate no longer refuses a plan for an L1 fee, and its profit cap is not net of one", () => {
    // $200 gross, $50 floor, 0.06 ETH ($180) evidence L1 fee: the bot used to veto L1_DATA_FEE_UNPROFITABLE itself
    const withFee = gate({ byOpportunity: { "base-x": { l2: l2() } } });
    assert.deepEqual(withFee.evaluations.map((e) => [e.status, e.reason ?? null]), [["PASSED", null]]);
    const cap = withFee.accepted[0].profitCap;
    assert.equal(Object.hasOwn(cap, "l1DataFeeWei"), false, "no L1 fee travels to the signer path");
    const noFee = gate({ byOpportunity: { "base-x": { l2: l2({ l1DataFeeWei: 0n }) } } });
    assert.equal(cap.capWei, noFee.accepted[0].profitCap.capWei, "the cap is the same whatever L1 fee the evidence states");
    // no L2 evidence at all on a rollup: the plan goes on to the signer, which reads the fee itself
    assert.deepEqual(gate({}).evaluations.map((e) => [e.status, e.chainId]), [["PASSED", 8453]]);
    // a stated fee on the bot's L2 accounting is still not a reason to refuse a plan that clears the gas-only floor
    assert.deepEqual(gate({ byOpportunity: { "base-x": { l2: l2({ l1DataFeeWei: null }) } } }).evaluations.map((e) => e.status), ["PASSED"]);
  });

  it("chain identity vetoes are unchanged: a mismatched or invalid L2 chain never reaches the signer path", () => {
    for (const [chainId, reason] of [[1, "L2_CHAIN_MISMATCH"], [true, "L2_CHAIN_INVALID"], ["8453", "L2_CHAIN_INVALID"]]) {
      const g = gate({ byOpportunity: { "base-x": { l2: l2({ chainId }) } } });
      assert.deepEqual([g.evaluations[0].reason, g.accepted.length], [reason, 0]);
    }
    const spoofed = R.applyOracleRebaseEvidenceGates({ candidates: [{ ...cand, plan: { ...plan, chainId: 1, chain: "ethereum" } }], evidence: {} });
    assert.equal(spoofed.accepted.length, 0, "a plan whose own chain disagrees with its verified scan chain is vetoed");
  });

  it("applyOracleRebaseProfitCaps no longer nets the V3 profit conversion of an L1 fee", () => {
    const [p] = R.applyOracleRebaseProfitCaps([{ id: "rebase_arb:x", expectedProfitWei: ETH, v3: { profitToWei: (r) => r }, profitCap: { capWei: ETH / 100n, l1DataFeeWei: ETH / 1000n } }]);
    assert.equal(p.expectedProfitWei, ETH / 100n);
    assert.equal(p.v3.profitToWei(ETH / 200n), ETH / 200n, "the signer subtracts the fee it reads; the bot must not subtract one first");
  });

  // ---- the real signer, in process, against the mock EVM (as w69_oracle_rebase_safety does) --------------------------
  const EXECUTOR = A(0xe7e7);
  const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
  const SHARE = A(0x31);
  const ID = "rebase-base-susds-drip-02"; // the sample scan's Base plan
  const route = {
    chainId: 8453, path: "FLASH_STEPS", profitToken: BASE_WETH, minProfit: "1000", flashUsdMicroToRaw: "1000000000000",
    flash: { kind: "BALANCER", provider: A(0xba), loanToken: BASE_WETH, amount: "FROM_PLAN" },
    steps: [
      { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: BASE_WETH, tokenOut: SHARE, fee: 100, recipient: "$EXECUTOR" },
      { kind: "erc4626Redeem", vault: SHARE, asset: BASE_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
    ],
  };
  const PROBED = ETH / 1000n; // the executor reports 0.001 ETH; the signer's minProfit is 90% of it (0.0009 ETH)
  const onCall = ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > PROBED ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROBED, minProfit]) } : { result: "0x" };
  };

  /** One real armed cycle on Base 8453: real runCycle, evidence gate, binder and signer; the chain's L1 fee is `chainL1FeeWei`. */
  async function armedBaseCycle({ chainL1FeeWei, oracleEvidence = null }) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: GWEI / 100n, onCall, l1FeeUpperBoundWei: chainL1FeeWei });
    try {
      const env = {
        ...armedEnv("ORACLE_REBASE", { keyFile: writeKeyFile(dir), chainId: 8453, executor: EXECUTOR, extra: { ORACLE_REBASE_SUBMIT_MODE_8453: "sequencer", ORACLE_REBASE_SEQUENCER_URLS_8453: SEQUENCER_URL } }),
        ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route }),
      };
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS });
      const live = await openOracleRebaseLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config, breaker,
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW_MS,
      });
      try {
        const doc = await runCycle({
          cfg, now: () => NOW_MS, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live,
          ...(oracleEvidence ? { oracleEvidence } : {}),
        });
        const ev = doc.oracleEvidenceGate.evaluations.find((e) => e.opportunityId === ID);
        const res = doc.liveExecution.results.find((r) => String(r.id).endsWith(ID));
        return { gate: [ev.status, ev.reason ?? null], signer: res ? [res.outcome, res.reason] : null, sends: mock.state.sequencerLog.length, feeReads: mock.state.l1FeeLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  // The chain prices the L1 fee at 0.0005 ETH; the signer carries it over one block (x1.125) = 0.0005625 ETH.
  // 0.0009 - 0.0005625 > 0: net positive after ONE deduction. 0.0009 - 0.0005 - 0.0005625 < 0: refused after two.
  const FEE = ETH / 2000n;
  const evidenceFee = { byOpportunity: { [ID]: { l2: { chainId: 8453, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: FEE, nativeUsdMicro: 3_000_000_000n, minNetProfitUsdMicro: 1n } } } };

  it("a plan net positive after ONE L1-fee deduction now broadcasts (it was refused when the bot charged the fee too)", async () => {
    const out = await armedBaseCycle({ chainL1FeeWei: FEE, oracleEvidence: evidenceFee });
    assert.deepEqual(out.gate, ["PASSED", null]);
    assert.ok(out.feeReads >= 1, "the signer read the chain's L1 fee itself");
    assert.deepEqual([out.signer?.[0], out.sends], ["BROADCAST", 1], JSON.stringify(out));
  });

  it("the same plan with no L1-fee evidence (the CLI default) reaches the signer, which charges the fee and sends once", async () => {
    const out = await armedBaseCycle({ chainL1FeeWei: FEE });
    assert.deepEqual(out.gate, ["PASSED", null]);
    assert.deepEqual([out.signer?.[0], out.sends], ["BROADCAST", 1], JSON.stringify(out));
  });

  it("the signer still refuses when its own L1-fee read makes the plan unprofitable; nothing is sent", async () => {
    for (const oracleEvidence of [evidenceFee, null]) {
      const out = await armedBaseCycle({ chainL1FeeWei: ETH / 1000n, oracleEvidence }); // 0.001125 ETH > 0.0009 ETH
      assert.deepEqual(out.gate, ["PASSED", null]);
      assert.ok(out.feeReads >= 1);
      assert.equal(out.signer?.[0], "UNPROFITABLE", JSON.stringify(out));
      assert.match(out.signer[1], /^NET_BELOW_MIN/);
      assert.equal(out.sends, 0);
    }
  });

  it("an L2 evidence entry for another chain still never reaches the signer", async () => {
    const wrong = { byOpportunity: { [ID]: { l2: { ...evidenceFee.byOpportunity[ID].l2, chainId: 1 } } } };
    const out = await armedBaseCycle({ chainL1FeeWei: FEE, oracleEvidence: wrong });
    assert.deepEqual([out.gate, out.signer, out.sends], [["VETOED", "L2_CHAIN_MISMATCH"], null, 0]);
  });
});
