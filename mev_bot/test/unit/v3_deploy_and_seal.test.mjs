// Wave 60 PR-B2: deterministic V3 + RedStone Atom deploy kit (mev_bot/v3/deploy_v3_and_atom.mjs) and the additive v3 seal
// verifier (mev_bot/v3/verify_v3_seal.mjs). Offline: no network, no real key; the armed path runs against injected fakes.
// Run: cd mev_bot && npm test
import { describe, test, before, after } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import {
  validateDeployConfig, buildV3DeployPlan, buildAtomDeployPlan, computeArtifactBytecodeSha256, loadDeployArtifact, compileV3Artifacts,
  deployRpcUrlProblem, chainProblem, parseDeployArgs, executeLiveDeploy, writeReceiptAtomic, stableStringify, TARGETS, RECEIPT_SCHEMA,
  sanitizeErrorText,
} from "../../v3/deploy_v3_and_atom.mjs";
import {
  verifyV3Seal, scanArmedDefaults, scanSecrets, buildV3Manifest, COVERED_FILES, loadV2Verifier,
} from "../../v3/verify_v3_seal.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const KIT = path.resolve(__dirname, "..", "..");
const REPO = path.resolve(KIT, "..");
const DEPLOY_CLI = path.join(KIT, "v3", "deploy_v3_and_atom.mjs");
const SEAL_CLI = path.join(KIT, "v3", "verify_v3_seal.mjs");

// Test-only throwaway keys (never funded). Addresses are derived, never typed.
const DEPLOYER_KEY = "0x" + "a1".repeat(32);
const DEPLOYER = new ethers.Wallet(DEPLOYER_KEY).address;
const OWNER = new ethers.Wallet("0x" + "b2".repeat(32)).address;
const TREASURY = new ethers.Wallet("0x" + "c3".repeat(32)).address;
const OPERATOR = new ethers.Wallet("0x" + "d4".repeat(32)).address;
const ARMED_ENV = Object.freeze({
  APEX_DEPLOY_ARMED: "1", APEX_DEPLOYER_KEY: DEPLOYER_KEY, APEX_OWNER_ADDRESS: OWNER, APEX_TREASURY_ADDRESS: TREASURY,
  APEX_OPERATOR_ADDRESS: OPERATOR, APEX_V3_DEPLOY_RPC_URL: "https://rpc.hyperliquid.xyz/evm",
});
const tmpDir = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-w60b2-${tag}-`));
const codes = (r) => r.errors.map((e) => e.split(":")[0]);

let ART_DIR;
let ARTS;
before(async () => {
  ART_DIR = tmpDir("art");
  await compileV3Artifacts({ artifactsDir: ART_DIR });
  ARTS = { v3: loadDeployArtifact("v3", { artifactsDir: ART_DIR }), atom: loadDeployArtifact("atom", { artifactsDir: ART_DIR }) };
});
after(() => fs.rmSync(ART_DIR, { recursive: true, force: true }));

// ================================================================================================= config
describe("validateDeployConfig", () => {
  test("dry run is the default and needs nothing armed", () => {
    assert.equal(parseDeployArgs([]).dryRun, true);
    assert.equal(parseDeployArgs(["--dry-run"]).broadcast, false);
    assert.throws(() => parseDeployArgs(["--dry-run", "--broadcast"]), /CONFLICTING_MODE/);
    const r = validateDeployConfig({ env: {} });
    assert.equal(r.ok, true);
    assert.equal(r.config.mode, "DEPLOY_DRY_RUN");
    assert.deepEqual(r.config.targets, ["v3", "atom"]);
    assert.ok(r.warnings.some((w) => w.startsWith("OWNER_ADDRESS_MISSING")));
  });

  test("broadcast refuses without APEX_DEPLOY_ARMED exactly 1", () => {
    for (const armed of [undefined, "0", "true", "1 ", "yes"]) {
      const r = validateDeployConfig({ env: { ...ARMED_ENV, APEX_DEPLOY_ARMED: armed }, broadcast: true });
      assert.equal(r.ok, false, `APEX_DEPLOY_ARMED=${armed}`);
      assert.ok(codes(r).includes("DEPLOY_NOT_ARMED"));
    }
    const ok = validateDeployConfig({ env: ARMED_ENV, broadcast: true });
    assert.equal(ok.ok, true, ok.errors.join("; "));
    assert.equal(ok.config.deployer, DEPLOYER);
  });

  test("broadcast refuses a missing or malformed deployer key and never echoes it", () => {
    const missing = validateDeployConfig({ env: { ...ARMED_ENV, APEX_DEPLOYER_KEY: "" }, broadcast: true });
    assert.ok(codes(missing).includes("DEPLOYER_KEY_MISSING"));
    const bad = validateDeployConfig({ env: { ...ARMED_ENV, APEX_DEPLOYER_KEY: "0x1234" }, broadcast: true });
    assert.ok(codes(bad).includes("DEPLOYER_KEY_INVALID"));
    const ok = validateDeployConfig({ env: ARMED_ENV, broadcast: true });
    const text = JSON.stringify(ok, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).toLowerCase();
    assert.equal(text.includes(DEPLOYER_KEY.slice(2).toLowerCase()), false);
  });

  test("cold-key separation: all 4 roles (owner / treasury / operator / deployer) must be pairwise distinct", () => {
    const cases = [
      [{ APEX_TREASURY_ADDRESS: OWNER }, "owner equals treasury"],
      [{ APEX_OPERATOR_ADDRESS: OWNER }, "owner equals operator"],
      [{ APEX_OPERATOR_ADDRESS: TREASURY }, "treasury equals operator"],
      [{ APEX_OWNER_ADDRESS: DEPLOYER }, "owner equals deployer"],
      [{ APEX_TREASURY_ADDRESS: DEPLOYER }, "treasury equals deployer"],
      [{ APEX_OPERATOR_ADDRESS: DEPLOYER }, "operator equals deployer"],
    ];
    for (const [patch, why] of cases) {
      for (const broadcast of [true, false]) {
        const r = validateDeployConfig({ env: { ...ARMED_ENV, ...patch }, broadcast });
        assert.equal(r.ok, false, why);
        assert.ok(r.errors.some((e) => e.startsWith("COLD_KEY_SEPARATION") && e.includes(why)), `${why}: ${r.errors}`);
      }
    }
    const missing = validateDeployConfig({ env: { ...ARMED_ENV, APEX_TREASURY_ADDRESS: "" }, broadcast: true });
    assert.ok(codes(missing).includes("TREASURY_ADDRESS_MISSING"));
    const zero = validateDeployConfig({ env: { ...ARMED_ENV, APEX_OWNER_ADDRESS: ethers.ZeroAddress }, broadcast: true });
    assert.ok(codes(zero).includes("OWNER_ADDRESS_ZERO"));
  });

  test("testnets, unknown chains and Atom outside HyperEVM are refused", () => {
    for (const id of [998, 11155111, 421614, 84532, 31337, 1337]) {
      assert.match(chainProblem(id), /^TESTNET_CHAIN_REFUSED/);
      assert.equal(validateDeployConfig({ env: ARMED_ENV, broadcast: true, target: "v3", chainId: id }).ok, false);
    }
    assert.match(chainProblem(56), /^CHAIN_NOT_ALLOWLISTED/);
    assert.match(chainProblem(1, "atom"), /^CHAIN_NOT_ALLOWED_FOR_TARGET/);
    assert.equal(chainProblem(1, "v3"), null);
    const atomOnMainnet = validateDeployConfig({ env: ARMED_ENV, broadcast: true, target: "atom", chainId: 1 });
    assert.ok(atomOnMainnet.errors.some((e) => e.startsWith("CHAIN_NOT_ALLOWED_FOR_TARGET")));
    assert.ok(validateDeployConfig({ env: {}, target: "nope" }).errors[0].startsWith("TARGET_INVALID"));
  });

  test("RPC SSRF guard: https:443, public DNS name, no userinfo / IP literal / local / testnet host", () => {
    const refused = {
      "http://rpc.hyperliquid.xyz/evm": "RPC_URL_NOT_HTTPS",
      "https://user:pw@rpc.hyperliquid.xyz/evm": "RPC_URL_USERINFO_FORBIDDEN",
      "https://127.0.0.1/": "SSRF_IP_LITERAL_REFUSED",
      "https://10.0.0.5/": "SSRF_IP_LITERAL_REFUSED",
      "https://[::1]/": "SSRF_IP_LITERAL_REFUSED",
      "https://0x7f.1/": "SSRF_IP_LITERAL_REFUSED",
      "https://localhost/": "SSRF_PRIVATE_HOSTNAME",
      "https://node.internal/": "SSRF_PRIVATE_HOSTNAME",
      "https://rpcbox/": "SSRF_PRIVATE_HOSTNAME",
      "https://rpc.hyperliquid-testnet.xyz/evm": "TESTNET_RPC_HOST_REFUSED",
      "https://eth-sepolia.provider.example/": "TESTNET_RPC_HOST_REFUSED",
      "https://rpc.hyperliquid.xyz:8545/evm": "RPC_PORT_FORBIDDEN",
      "https://rpc.hyperliquid.xyz/evm#frag": "RPC_URL_FRAGMENT_FORBIDDEN",
      "not a url": "RPC_URL_INVALID",
    };
    for (const [url, code] of Object.entries(refused)) {
      assert.equal(deployRpcUrlProblem(url), code, url);
      const r = validateDeployConfig({ env: { ...ARMED_ENV, APEX_V3_DEPLOY_RPC_URL: url }, broadcast: true });
      assert.ok(codes(r).includes(code), `${url}: ${r.errors}`);
    }
    assert.equal(deployRpcUrlProblem("https://rpc.hyperliquid.xyz/evm"), null);
    assert.ok(codes(validateDeployConfig({ env: { ...ARMED_ENV, APEX_V3_DEPLOY_RPC_URL: "" }, broadcast: true, target: "v3", chainId: 1 }))
      .includes("RPC_URL_MISSING"));
  });

  test("Atom bid caps: integer wei, per-tx <= daily", () => {
    assert.ok(codes(validateDeployConfig({ env: { APEX_ATOM_PER_TX_BID_CAP_WEI: "1.5" } })).includes("ATOM_BID_CAP_INVALID"));
    assert.ok(codes(validateDeployConfig({ env: { APEX_ATOM_PER_TX_BID_CAP_WEI: "10", APEX_ATOM_DAILY_BID_CAP_WEI: "5" } })).includes("ATOM_BID_CAP_INVALID"));
    const ok = validateDeployConfig({ env: { APEX_ATOM_PER_TX_BID_CAP_WEI: "5", APEX_ATOM_DAILY_BID_CAP_WEI: "10" } });
    assert.equal(ok.config.perTxBidCapWei, 5n);
    assert.equal(ok.config.dailyBidCapWei, 10n);
  });
});

// ================================================================================================= artifacts and plans
describe("artifacts and deterministic plans", () => {
  test("artifact SHA-256 equals the sealed-kit definition and tampering is refused", () => {
    const want = crypto.createHash("sha256").update(ARTS.v3.bytecode, "utf-8").digest("hex");
    assert.equal(computeArtifactBytecodeSha256(ARTS.v3), want);
    assert.equal(computeArtifactBytecodeSha256(path.join(ART_DIR, TARGETS.v3.artifactFile)), want);
    const flipped = ARTS.v3.bytecode.slice(0, -2) + (ARTS.v3.bytecode.endsWith("00") ? "01" : "00");
    assert.throws(() => computeArtifactBytecodeSha256({ ...ARTS.v3, bytecode: flipped }), /ARTIFACT_BYTECODE_TAMPERED/);
    assert.throws(() => computeArtifactBytecodeSha256({ ...ARTS.v3, bytecode: "0x" }), /ARTIFACT_BYTECODE_INVALID/);
    assert.throws(() => computeArtifactBytecodeSha256({ ...ARTS.v3, deployedBytecode: ARTS.atom.deployedBytecode }), /ARTIFACT_RUNTIME_TAMPERED/);
  });

  test("loadDeployArtifact refuses missing, mismatched and stale artifacts", () => {
    const dir = tmpDir("stale");
    try {
      assert.throws(() => loadDeployArtifact("v3", { artifactsDir: dir }), /ARTIFACT_MISSING/);
      fs.writeFileSync(path.join(dir, TARGETS.v3.artifactFile), JSON.stringify({ ...ARTS.v3, sourceSha256: "0".repeat(64) }));
      assert.throws(() => loadDeployArtifact("v3", { artifactsDir: dir }), /ARTIFACT_STALE/);
      fs.writeFileSync(path.join(dir, TARGETS.v3.artifactFile), JSON.stringify(ARTS.atom));
      assert.throws(() => loadDeployArtifact("v3", { artifactsDir: dir }), /ARTIFACT_CONTRACT_MISMATCH/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  test("V3 plan is deterministic and encodes (owner, operator, treasury)", () => {
    const a = buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY });
    const b = buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER.toLowerCase(), operator: OPERATOR, treasury: TREASURY });
    assert.equal(a.planSha256, b.planSha256);
    assert.equal(a.initCodeSha256, b.initCodeSha256);
    assert.equal(a.data.startsWith(ARTS.v3.bytecode), true);
    const [o, op, t] = ethers.AbiCoder.defaultAbiCoder().decode(["address", "address", "address"], a.constructorArgsHex);
    assert.deepEqual([o, op, t], [OWNER, OPERATOR, TREASURY]);
    assert.equal(a.bigBlocks, true);
    assert.equal(a.receiptFile, "deployed_v3_executor.json");
    const c = buildV3DeployPlan({ artifact: ARTS.v3, owner: TREASURY, operator: OPERATOR, treasury: OWNER });
    assert.notEqual(c.planSha256, a.planSha256);
    const eth = buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY, chainId: 1 });
    assert.equal(eth.bigBlocks, false);
    assert.throws(() => buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OWNER, treasury: TREASURY }), /COLD_KEY_SEPARATION/);
    assert.throws(() => buildV3DeployPlan({ artifact: ARTS.v3, owner: ethers.ZeroAddress, operator: OPERATOR, treasury: TREASURY }), /OWNER_ADDRESS_INVALID/);
    assert.throws(() => buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY, chainId: 998 }), /TESTNET_CHAIN_REFUSED/);
    assert.throws(() => buildV3DeployPlan({ artifact: ARTS.atom, owner: OWNER, operator: OPERATOR, treasury: TREASURY }), /ARTIFACT_CONTRACT_MISMATCH/);
    assert.equal(stableStringify({ b: 1n, a: [2n] }), '{"a":["2"],"b":"1"}');
  });

  test("Atom plan encodes caps, HyperEVM only", () => {
    const p = buildAtomDeployPlan({ artifact: ARTS.atom, owner: OWNER, operator: OPERATOR, treasury: TREASURY, perTxBidCapWei: 5n, dailyBidCapWei: 10n });
    const dec = ethers.AbiCoder.defaultAbiCoder().decode(["address", "address", "address", "uint256", "uint256"], p.constructorArgsHex);
    assert.deepEqual([dec[0], dec[1], dec[2], dec[3], dec[4]], [OWNER, OPERATOR, TREASURY, 5n, 10n]);
    assert.equal(p.receiptFile, "deployed_atom_adapter.json");
    assert.throws(() => buildAtomDeployPlan({ artifact: ARTS.atom, owner: OWNER, operator: OPERATOR, treasury: TREASURY, perTxBidCapWei: 11n, dailyBidCapWei: 10n }), /ATOM_BID_CAP_INVALID/);
    assert.throws(() => buildAtomDeployPlan({ artifact: ARTS.atom, owner: OWNER, operator: OPERATOR, treasury: TREASURY, chainId: 1 }), /CHAIN_NOT_ALLOWED_FOR_TARGET/);
  });

  test("dry-run CLI prints both plans and sends nothing", () => {
    const env = { PATH: process.env.PATH, SYSTEMROOT: process.env.SYSTEMROOT, APEX_OWNER_ADDRESS: OWNER, APEX_TREASURY_ADDRESS: TREASURY, APEX_OPERATOR_ADDRESS: OPERATOR };
    const r = spawnSync(process.execPath, [DEPLOY_CLI, "--json", "--artifacts-dir", ART_DIR], { env, encoding: "utf-8" });
    assert.equal(r.status, 0, r.stderr);
    const report = JSON.parse(r.stdout);
    assert.equal(report.liveBroadcast, false);
    assert.deepEqual(report.plans.map((p) => p.contractName), ["ApexAtomicFlashExecutorV3", "ApexRedStoneAtomAdapter"]);
    assert.equal("data" in report.plans[0], false);
    const unarmed = spawnSync(process.execPath, [DEPLOY_CLI, "--broadcast", "--artifacts-dir", ART_DIR, "--out-dir", path.join(ART_DIR, "out")],
      { env: { ...env, APEX_DEPLOYER_KEY: DEPLOYER_KEY }, encoding: "utf-8" });
    assert.equal(unarmed.status, 1);
    assert.match(unarmed.stderr, /CONSTITUTIONAL_GUARD.*DEPLOY_NOT_ARMED/);
    assert.equal((unarmed.stdout + unarmed.stderr).toLowerCase().includes(DEPLOYER_KEY.slice(2)), false);
    assert.equal(fs.existsSync(path.join(ART_DIR, "out")), false);
  });
});

// ================================================================================================= armed path on fakes
function fakeChain({ chainId = 999, failSend = false, balance = 10n ** 20n } = {}) {
  const wallet = new ethers.Wallet(DEPLOYER_KEY);
  const sent = [];
  const byHash = new Map();
  const codeAt = new Map();
  const events = [];
  const plansByData = new Map();
  const fakeWallet = {
    getAddress: async () => wallet.address,
    sendTransaction: async (tx) => {
      if (failSend) throw new Error("rpc refused");
      events.push(`deploy:${tx.nonce}`);
      const hash = ethers.keccak256(ethers.toUtf8Bytes(`tx${tx.nonce}`));
      const addr = ethers.getCreateAddress({ from: wallet.address, nonce: tx.nonce });
      sent.push(tx);
      byHash.set(hash, { addr, tx });
      codeAt.set(addr, plansByData.get(tx.data));
      return { hash };
    },
  };
  const provider = {
    getTransactionCount: async () => 7,
    estimateGas: async () => 2_000_000n,
    getBalance: async () => balance,
    waitForTransaction: async (hash) => ({ status: 1, contractAddress: byHash.get(hash).addr, blockNumber: 123, gasUsed: 1_900_000n, hash }),
    getCode: async (addr) => codeAt.get(addr) ?? "0x",
  };
  const setBigBlocksImpl = async (_w, enable) => {
    events.push(enable ? "big:on" : "big:off");
  };
  const register = (plans) => {
    for (const p of plans) plansByData.set(p.data, (p.target === "v3" ? ARTS.v3 : ARTS.atom).deployedBytecode);
  };
  return { fakeWallet, provider, setBigBlocksImpl, events, sent, register, chainId };
}

const rolesFromPlan = async (_addr, plan) => ({ owner: plan.constructorArgs.owner, operator: plan.constructorArgs.operator, treasury: plan.constructorArgs.treasury });
const FEES = { maxFeePerGas: 1_000_000_000n, maxPriorityFeePerGas: 0n };
const bothPlans = () => [
  buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY }),
  buildAtomDeployPlan({ artifact: ARTS.atom, owner: OWNER, operator: OPERATOR, treasury: TREASURY }),
];

describe("executeLiveDeploy (injected fakes)", () => {
  test("HyperEVM: big blocks on -> deploy both -> big blocks off; 0600 receipts with zero key material", async () => {
    const out = tmpDir("out");
    const c = fakeChain();
    const plans = bothPlans();
    c.register(plans);
    const res = await executeLiveDeploy({
      plans, wallet: c.fakeWallet, provider: c.provider, chainId: 999, outDir: out, fees: FEES, setBigBlocksImpl: c.setBigBlocksImpl,
      readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], forbidden: [DEPLOYER_KEY], log: () => {},
    });
    assert.deepEqual(c.events, ["big:on", "deploy:7", "deploy:8", "big:off"]);
    assert.equal(res.receipts.length, 2);
    const v3 = JSON.parse(fs.readFileSync(path.join(out, "deployed_v3_executor.json"), "utf-8"));
    const atom = JSON.parse(fs.readFileSync(path.join(out, "deployed_atom_adapter.json"), "utf-8"));
    assert.equal(v3.schema, RECEIPT_SCHEMA);
    assert.equal(v3.contractAddress, ethers.getCreateAddress({ from: DEPLOYER, nonce: 7 }));
    assert.equal(atom.contractAddress, ethers.getCreateAddress({ from: DEPLOYER, nonce: 8 }));
    assert.equal(v3.chainId, 999);
    assert.equal(v3.bytecodeSha256, computeArtifactBytecodeSha256(ARTS.v3));
    assert.deepEqual([v3.ownerAddress, v3.treasuryAddress, v3.operatorAddress, v3.deployerAddress], [OWNER, TREASURY, OPERATOR, DEPLOYER]);
    assert.ok(Object.values(v3.verified).every(Boolean));
    assert.deepEqual(v3.bigBlocks, { used: true, revertedToSmall: true });
    for (const f of res.receipts) {
      const raw = fs.readFileSync(f, "utf-8").toLowerCase();
      assert.equal(raw.includes(DEPLOYER_KEY.slice(2)), false);
      if (process.platform !== "win32") assert.equal(fs.statSync(f).mode & 0o777, 0o600);
    }
    assert.equal(fs.existsSync(path.join(out, "deploy_v3_and_atom.lock")), false);
    await assert.rejects(executeLiveDeploy({
      plans, wallet: c.fakeWallet, provider: c.provider, chainId: 999, outDir: out, fees: FEES, setBigBlocksImpl: c.setBigBlocksImpl,
      readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], log: () => {},
    }), /ALREADY_DEPLOYED/);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("a failed deployment still switches big blocks off (finally) and writes no receipt", async () => {
    const out = tmpDir("fail");
    const c = fakeChain({ failSend: true });
    await assert.rejects(executeLiveDeploy({
      plans: bothPlans(), wallet: c.fakeWallet, provider: c.provider, chainId: 999, outDir: out, fees: FEES,
      setBigBlocksImpl: c.setBigBlocksImpl, readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], log: () => {},
    }), /rpc refused/);
    assert.deepEqual(c.events, ["big:on", "big:off"]);
    assert.deepEqual(fs.readdirSync(out), []);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("big blocks off is retried; still on after retries fails loudly after the receipts", async () => {
    const out = tmpDir("off");
    const c = fakeChain();
    const plans = bothPlans();
    c.register(plans);
    let offCalls = 0;
    const toggle = async (_w, enable) => {
      if (!enable) {
        offCalls += 1;
        throw new Error("exchange 502");
      }
    };
    await assert.rejects(executeLiveDeploy({
      plans, wallet: c.fakeWallet, provider: c.provider, chainId: 999, outDir: out, fees: FEES, setBigBlocksImpl: toggle,
      readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], log: () => {},
    }), /BIG_BLOCKS_STILL_ON/);
    assert.equal(offCalls, 3);
    assert.equal(fs.existsSync(path.join(out, "deployed_v3_executor.json")), true);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("non-HyperEVM chains never toggle big blocks; halt files, low balance and wrong roles refuse", async () => {
    const out = tmpDir("eth");
    const c = fakeChain({ chainId: 1 });
    const plan = buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY, chainId: 1 });
    c.register([plan]);
    const base = { plans: [plan], wallet: c.fakeWallet, provider: c.provider, chainId: 1, fees: FEES, readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], log: () => {} };
    const halt = path.join(out, "GLOBAL_HALT");
    fs.writeFileSync(halt, "{}");
    await assert.rejects(executeLiveDeploy({ ...base, outDir: out, haltFiles: [halt] }), /HALT_FILE_PRESENT/);
    await assert.rejects(executeLiveDeploy({ ...base, outDir: path.join(out, "poor"), provider: { ...c.provider, getBalance: async () => 1n } }), /INSUFFICIENT_GAS/);
    await assert.rejects(executeLiveDeploy({ ...base, outDir: path.join(out, "roles"), readRoles: async () => ({ owner: OPERATOR, operator: OPERATOR, treasury: TREASURY }) }),
      /POST_DEPLOY_VERIFICATION_FAILED/);
    const res = await executeLiveDeploy({ ...base, outDir: path.join(out, "ok") });
    assert.equal(res.bigBlocks.used, false);
    assert.equal(c.events.some((e) => e.startsWith("big:")), false);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("--target both: a later failure still writes the confirmed contract's receipt, so a rerun cannot deploy it twice", async () => {
    const out = tmpDir("partial");
    const c = fakeChain();
    const plans = bothPlans();
    c.register(plans);
    const send = c.fakeWallet.sendTransaction;
    const wallet = { ...c.fakeWallet, sendTransaction: async (tx) => (tx.nonce === 8 ? Promise.reject(new Error("rpc 503")) : send(tx)) };
    const args = { plans, wallet, provider: c.provider, chainId: 999, outDir: out, fees: FEES, setBigBlocksImpl: c.setBigBlocksImpl,
      readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], forbidden: [DEPLOYER_KEY], log: () => {} };
    await assert.rejects(executeLiveDeploy(args), /rpc 503/);
    const v3 = JSON.parse(fs.readFileSync(path.join(out, "deployed_v3_executor.json"), "utf-8"));
    assert.equal(v3.status, "CONFIRMED");
    assert.ok(Object.values(v3.verified).every(Boolean));
    assert.equal(fs.existsSync(path.join(out, "deployed_atom_adapter.json")), false);
    assert.equal(fs.existsSync(path.join(out, "deploy_v3_and_atom.lock")), false);
    await assert.rejects(executeLiveDeploy({ ...args, wallet: c.fakeWallet }), /ALREADY_DEPLOYED/);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("a sent but unconfirmed deployment is recorded SENT_UNCONFIRMED and blocks a blind resend", async () => {
    const out = tmpDir("unconf");
    const c = fakeChain({ chainId: 1 });
    const plan = buildV3DeployPlan({ artifact: ARTS.v3, owner: OWNER, operator: OPERATOR, treasury: TREASURY, chainId: 1 });
    c.register([plan]);
    const args = { plans: [plan], wallet: c.fakeWallet, provider: { ...c.provider, waitForTransaction: async () => null }, chainId: 1,
      outDir: out, fees: FEES, readRoles: rolesFromPlan, sleepImpl: async () => {}, haltFiles: [], forbidden: [DEPLOYER_KEY], log: () => {} };
    await assert.rejects(executeLiveDeploy(args), /DEPLOY_NOT_CONFIRMED/);
    const r = JSON.parse(fs.readFileSync(path.join(out, "deployed_v3_executor.json"), "utf-8"));
    assert.equal(r.status, "SENT_UNCONFIRMED");
    assert.equal(r.txHash, ethers.keccak256(ethers.toUtf8Bytes("tx7")));
    assert.equal(Object.values(r.verified).some(Boolean), false);
    await assert.rejects(executeLiveDeploy({ ...args, provider: c.provider }), /ALREADY_DEPLOYED/);
    assert.equal(c.sent.length, 1);
    fs.rmSync(out, { recursive: true, force: true });
  });

  test("sanitizeErrorText strips RPC URL paths / queries and the deployer key", () => {
    const err = new Error(`bad response (requestUrl="https://rpc.example.com/v1/SECRETAPIKEY123?key=abc", key ${DEPLOYER_KEY} ${DEPLOYER_KEY.slice(2)})`);
    const msg = sanitizeErrorText(err, [DEPLOYER_KEY]);
    assert.equal(msg.includes("SECRETAPIKEY123"), false);
    assert.equal(msg.includes("key=abc"), false);
    assert.equal(msg.toLowerCase().includes(DEPLOYER_KEY.slice(2)), false);
    assert.ok(msg.includes("rpc.example.com"));
  });

  test("writeReceiptAtomic refuses a document that carries the key", () => {
    const out = tmpDir("rcpt");
    assert.throws(() => writeReceiptAtomic(path.join(out, "r.json"), { note: DEPLOYER_KEY }, { forbidden: [DEPLOYER_KEY] }), /RECEIPT_CONTAINS_SECRET/);
    assert.equal(fs.existsSync(path.join(out, "r.json")), false);
    fs.rmSync(out, { recursive: true, force: true });
  });
});

// ================================================================================================= v3 seal verifier
describe("verify_v3_seal", () => {
  test("covers the V3 / Atom kit and passes on the repository (v2 lock read-only, 28/28)", async () => {
    for (const f of ["contracts/ApexAtomicFlashExecutorV3.sol", "contracts/ApexRedStoneAtomAdapter.sol", "mev_bot/v3/v3_fast_keeper.mjs",
      "mev_bot/v3/v3_felix_ws_keeper.mjs", "mev_bot/v3/atom_oev_solver.mjs", "mev_bot/v3/v3_fast_rpc.mjs", "mev_bot/v3/v3_local_sizer.mjs",
      "mev_bot/v3/deploy_v3_and_atom.mjs"]) assert.ok(COVERED_FILES.includes(f), f);
    const lockBefore = fs.readFileSync(path.join(KIT, "launch_lock.json"), "utf-8");
    const r = verifyV3Seal({ v2Verify: await loadV2Verifier() });
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.v2LaunchLock.checkedFiles, 28);
    assert.equal(fs.readFileSync(path.join(KIT, "launch_lock.json"), "utf-8"), lockBefore);
    const withArt = verifyV3Seal({ requireArtifact: true, artifactsDir: ART_DIR });
    assert.equal(withArt.ok, true, withArt.errors.join("; "));
    assert.ok(withArt.artifacts.every((a) => a.ok));
  });

  test("standing LIVE_ARMED defaults are found; gated reads are not", () => {
    const bad = [
      'const armed = env.APEX_MEV_V3_LIVE_ARMED ?? "1";',
      "const armed = process.env.APEX_ATOM_OEV_LIVE_ARMED || '1';",
      'process.env.APEX_MEV_V3_LIVE_ARMED = "1";',
      'const env2 = { ...env, APEX_MEV_LIVE_ARMED: "1" };',
      "function run({ liveArmed = true } = {}) {}",
      "export APEX_FELIX_LIVE_ARMED=1",
    ];
    for (const line of bad) assert.equal(scanArmedDefaults(line).length > 0, true, line);
    const good = [
      'const armed = env.APEX_MEV_V3_LIVE_ARMED === "1";',
      'return { ...env, APEX_MEV_LIVE_ARMED: armed ? "1" : "0" };',
      " * it signs only with APEX_ATOM_OEV_LIVE_ARMED=1 AND APEX_MEV_V3_LIVE_ARMED=1",
      'if (env.APEX_MEV_LIVE_ARMED !== "1") return;',
    ];
    for (const line of good) assert.deepEqual(scanArmedDefaults(line), [], line);
  });

  test("embedded keys and secrets are found", () => {
    const pem = "-----BEGIN EC PRIV" + "ATE KEY-----";
    const bad = [`const k = "${DEPLOYER_KEY}";`, pem, "headers: { authorization: 'Bearer abcdefghijklmnopqrstuvwxyz' }",
      'const APEX_DEPLOYER_KEY = "abcdefABCDEF0123456789";', `APEX_SOLVER_KEY=${"ab".repeat(32)}`,
      `const k = [${Array.from({ length: 32 }, (_, i) => i).join(", ")}];`];
    for (const line of bad) assert.equal(scanSecrets(line).length > 0, true, line);
    for (const line of ['const raw = String(env.APEX_DEPLOYER_KEY ?? "").trim();', "const h = ethers.id('x');"]) {
      assert.deepEqual(scanSecrets(line), [], line);
    }
  });

  test("tamper refusal against a v3 manifest, a planted arming default, a planted key and a stale artifact", () => {
    const root = tmpDir("seal");
    try {
      for (const rel of COVERED_FILES) {
        fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true });
        fs.copyFileSync(path.join(REPO, rel), path.join(root, rel));
      }
      const art = path.join(root, "mev_bot", "artifacts");
      fs.mkdirSync(art, { recursive: true });
      for (const t of Object.values(TARGETS)) fs.copyFileSync(path.join(ART_DIR, t.artifactFile), path.join(art, t.artifactFile));
      const manifestPath = path.join(root, "mev_bot", "v3", "v3_seal.json");
      const clean = verifyV3Seal({ root, requireArtifact: true });
      assert.equal(clean.ok, true, clean.errors.join("; "));
      fs.writeFileSync(manifestPath, JSON.stringify(buildV3Manifest(clean)));
      assert.equal(verifyV3Seal({ root, requireArtifact: true, requireManifest: true }).ok, true);

      const sizer = path.join(root, "mev_bot", "v3", "v3_local_sizer.mjs");
      fs.appendFileSync(sizer, "\n// harmless edit\n");
      const modified = verifyV3Seal({ root, requireArtifact: true });
      assert.equal(modified.ok, false);
      assert.ok(modified.errors.some((e) => e.startsWith("MODIFIED: mev_bot/v3/v3_local_sizer.mjs")));

      fs.rmSync(manifestPath);
      fs.copyFileSync(path.join(REPO, "mev_bot/v3/v3_local_sizer.mjs"), sizer);
      assert.equal(verifyV3Seal({ root, requireManifest: true }).errors.some((e) => e.startsWith("MISSING_V3_MANIFEST")), true);

      const keeper = path.join(root, "mev_bot", "v3", "v3_fast_keeper.mjs");
      fs.appendFileSync(keeper, '\nconst forced = process.env.APEX_MEV_V3_LIVE_ARMED ?? "1";\n');
      const armed = verifyV3Seal({ root });
      assert.ok(armed.armedDefaultFindings.some((f) => f.file === "mev_bot/v3/v3_fast_keeper.mjs"));
      fs.copyFileSync(path.join(REPO, "mev_bot/v3/v3_fast_keeper.mjs"), keeper);

      fs.appendFileSync(path.join(root, "mev_bot", "v3", "atom_oev_solver.mjs"), `\nconst solverKey = "${DEPLOYER_KEY}";\n`);
      const leaked = verifyV3Seal({ root });
      assert.ok(leaked.secretFindings.some((f) => f.code === "EMBEDDED_SECRET:HEX64_LITERAL"));
      fs.copyFileSync(path.join(REPO, "mev_bot/v3/atom_oev_solver.mjs"), path.join(root, "mev_bot", "v3", "atom_oev_solver.mjs"));

      fs.appendFileSync(path.join(root, "contracts", "ApexRedStoneAtomAdapter.sol"), "\n// edited after compile\n");
      const stale = verifyV3Seal({ root, requireArtifact: true });
      assert.ok(stale.errors.some((e) => e.startsWith("ARTIFACT_STALE: artifacts/ApexRedStoneAtomAdapter.json")));
      const a = JSON.parse(fs.readFileSync(path.join(art, TARGETS.v3.artifactFile), "utf-8"));
      fs.writeFileSync(path.join(art, TARGETS.v3.artifactFile), JSON.stringify({ ...a, bytecode: a.bytecode.slice(0, -2) + "fe" }));
      assert.ok(verifyV3Seal({ root, requireArtifact: true }).errors.some((e) => e.startsWith("ARTIFACT_BYTECODE_TAMPERED")));
      fs.rmSync(art, { recursive: true });
      assert.ok(verifyV3Seal({ root, requireArtifact: true }).errors.some((e) => e.startsWith("MISSING_ARTIFACT")));
      assert.equal(verifyV3Seal({ root }).errors.some((e) => e.startsWith("MISSING_ARTIFACT")), false);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  test("CLI --json passes on the repository and exits 1 on a tampered root", () => {
    const ok = spawnSync(process.execPath, [SEAL_CLI, "--json"], { encoding: "utf-8" });
    assert.equal(ok.status, 0, ok.stderr);
    const report = JSON.parse(ok.stdout);
    assert.equal(report.ok, true);
    assert.equal(report.v2LaunchLock.ok, true);
    const root = tmpDir("cli");
    try {
      for (const rel of COVERED_FILES) {
        fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true });
        fs.copyFileSync(path.join(REPO, rel), path.join(root, rel));
      }
      fs.appendFileSync(path.join(root, "mev_bot", "v3", "v3_felix_ws_keeper.mjs"), '\nconst x = { APEX_FELIX_LIVE_ARMED: "1" };\n');
      const bad = spawnSync(process.execPath, [SEAL_CLI, "--json", "--root", root], { encoding: "utf-8" });
      assert.equal(bad.status, 1);
      assert.equal(JSON.parse(bad.stdout).ok, false);
      const sealNoEnv = spawnSync(process.execPath, [SEAL_CLI, "--seal", "--root", root, "--out", path.join(root, "m.json")],
        { encoding: "utf-8", env: { PATH: process.env.PATH, SYSTEMROOT: process.env.SYSTEMROOT } });
      assert.equal(sealNoEnv.status, 1);
      assert.match(sealNoEnv.stderr, /APEX_RESEAL_V3_LOCK/);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});
