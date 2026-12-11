/**
 * W68 keepers_evm, cross-vendor review round 7 of PR #731 (reviewed head b2db0eea). Regression tests built on the
 * reviewer's repros (attack_r7_verified.mjs: POC_1, POC_2A, POC_2B):
 *   P1-1  provider identity is the registrable domain (eTLD+1, small built-in multi-label suffix list; IP literals as
 *         is; RFC 2606 / 6761 fixture names keep their full hostname): two subdomains of ONE provider are one witness
 *         for the armed preflight (ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS / _SCAN_RPC_HOSTS) and for the failover client's
 *         "HOSTS" corroboration;
 *   P1-2a two endpoints glitching to one future / forked head never outvote the anchor AND the wall clock ("HOSTS"
 *         needs the wall clock to agree); a head the wall clock refuses as future while the anchor's raw verdict also
 *         called it future is never attested (no floor / anchor reset); a head the wall clock puts in the future is
 *         not preferred over another host whose own current Date the wall clock agrees with (cold start included);
 *   P1-2b HEAD_REGRESSED with every clock calling the head current (a poisoned floor) is surfaced like an anchor-only
 *         refusal: anchorBlocked, keeper status healthy=false (HEAD_ANCHOR_BLOCKED), heartbeat_ms frozen, so
 *         fleet_supervisor's deadman restarts the keeper (the floor is process memory).
 * Wall clock, monotonic clock and HTTP Date are injected; nothing waits in real time. Pure node:test, no network: every
 * URL (provider-looking names included, needed to exercise eTLD+1) is answered by a fixture; keys are throwaway test
 * keys. Nothing is armed outside a test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  GWEI,
  MULTICALL3_ADDRESS,
  WAD,
  headEvidenceKey,
  makeFailoverEvmRpc,
  openScan,
  padUint256,
  resetFailoverHealth,
  rpcProviderKey,
} from "../../evm_rpc.mjs";
import { PEG_KEEPER_SELECTORS } from "../../pegkeeper_v2.mjs";
import {
  armedChainRpcHostProblems,
  armedChainScanHostProblems,
  loadRunnerConfig,
  main as runKeeperMain,
  runKeeperCycle,
} from "../../keeper_runner.mjs";
import * as S from "../../evm_live_signer.mjs";
import { readHeartbeat } from "../../../deploy/fleet_supervisor.mjs";
import { answerBatch, parentOf } from "./attested_multicall_fixture.mjs";
import { tempDir, writeKeyFile } from "./live_harness.mjs";
import { answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

const w = (n) => padUint256(BigInt(n));
const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(label).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const okWord = (v) => ({ success: true, returnData: `0x${w(v)}` });
const MC = MULTICALL3_ADDRESS.toLowerCase();
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const FEED_SEL = { decimals: "0x313ce567" };
const POOL = { id: "pk0", address: "0x1111111111111111111111111111111111111111", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const T = 1_800_000_000;
const COMET = "0xc3d688b66703497daa19211eedff47f25384cdc3";
const ABSORB_SEL = "0x82cde6e8";
const E6 = 1_000_000n;
const E8 = 100_000_000n;
const httpDate = (s) => new Date(s * 1_000).toUTCString();
const breakerOk = () => ({ check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} });
const touch = (scan) => scan.multicall3([{ target: POOL.address, allowFailure: true, callData: "0x12345678" }]);

function reply(body, payload, date = null) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (date) headers.set("Date", date);
  return { ok: true, status: 200, headers, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) };
}

/** One node (the reviewer's fixture): head, ETH at `usd`, PegKeeper pays `pegRewardUsd`; also the signer-head batch. */
function nodeReply(body, node, date = null) {
  const chain = node.chain ?? 1;
  const parentHash = parentOf(node.hash);
  const ok = (result) => reply(body, { result }, date);
  switch (body.method) {
    case "eth_chainId": return ok(wire(chain));
    case "eth_getBlockByNumber": return ok({ number: wire(node.number), hash: node.hash, parentHash, timestamp: wire(node.timestamp), baseFeePerGas: wire(node.baseFeeWei ?? 25n * GWEI) });
    case "eth_getBalance": return ok(wire(WAD));
    case "eth_getTransactionCount": return ok("0x0");
    case "eth_getTransactionReceipt": return ok(null);
    case "eth_estimateGas": return ok(wire(node.estimateGas ?? 230_000));
    case "eth_call": {
      const tag = body.params[1];
      if (tag && typeof tag === "object" && tag.blockHash !== node.hash) return reply(body, { error: { code: -32000, message: "header not found" } }, date);
      const tx = body.params[0];
      const pkWord = answerPegKeeperMembership(tx, [POOL]); // W69 r2: the armed startup PegKeeper membership proof
      if (pkWord) return ok(pkWord);
      if (String(tx.to).toLowerCase() === MC) {
        return ok(answerBatch(tx.data, { chain, number: node.number, parentHash }, (calls) => calls.map((c) => {
          if (c.target.toLowerCase() === FEED) {
            return c.callData === FEED_SEL.decimals ? okWord(8) : { success: true, returnData: `0x${[100, BigInt(node.usd ?? 3_000) * 10n ** 8n, node.timestamp - 5, node.timestamp - 5, 100].map(w).join("")}` };
          }
          if (c.callData === PEG_KEEPER_SELECTORS.estimateCallerProfit) return okWord((node.pegRewardUsd ?? 50n) * WAD);
          if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return okWord(node.timestamp - 5_000);
          if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return okWord(900);
          return okWord(10n ** 24n);
        })));
      }
      if (node.onCall) return ok(node.onCall(tx));
      return ok(`0x${w((node.pegRewardUsd ?? 50n) * WAD)}`);
    }
    default: throw new Error(`fixture: ${body.method} must never be sent`);
  }
}

const FORK_HEAD = { number: 22_000_000, hash: hashOf("fork-22m"), timestamp: T + 86_400 };
const honestAt = (ts) => {
  const bn = 21_000_000 + Math.floor((ts - T) / 12);
  return { number: bn, hash: hashOf(`real-${bn}`), timestamp: ts };
};

// =====================================================================================================================
// P1-1: provider identity = registrable domain
// =====================================================================================================================
test("r7 P1-1 rpcProviderKey: subdomains of one provider share a key; multi-label suffixes, IP literals and RFC 2606 fixture names keep their identity", () => {
  const same = [
    ["https://a.base.quiknode.pro/K1/", "https://b.base.quiknode.pro/K2/", "quiknode.pro"],
    ["https://eth-mainnet.g.alchemy.com/v2/K", "https://eth-us-east.g.alchemy.com/v2/K", "alchemy.com"],
    ["https://rpc.ankr.com/eth/K", "https://premium.ankr.com/eth/K", "ankr.com"],
    ["https://nd-1.p2pify.com/K", "https://ND-2.P2PIFY.COM./K", "p2pify.com"],
    ["https://a.rpc.example.co.uk/K", "https://b.rpc.example.co.uk/K", "example.co.uk"],
    ["https://one.node.co.jp/", "https://two.node.co.jp/", "node.co.jp"],
  ];
  for (const [a, b, key] of same) {
    assert.equal(rpcProviderKey(a), key, a);
    assert.equal(rpcProviderKey(b), key, b);
  }
  assert.notEqual(rpcProviderKey("https://rpc.provider-a.co.uk/"), rpcProviderKey("https://rpc.provider-b.co.uk/"), "co.uk is a public suffix: two registrants are two providers");
  assert.equal(rpcProviderKey("https://mainnet.infura.io/v3/K"), "infura.io");
  assert.equal(rpcProviderKey("http://127.0.0.1:8545"), "127.0.0.1");
  assert.notEqual(rpcProviderKey("https://10.0.0.1/"), rpcProviderKey("https://10.0.0.2/"), "IP literals stay as is");
  assert.equal(rpcProviderKey("https://[::1]:8545/"), "127.0.0.1", "every loopback form is one identity (w69 IP-literal rule)");
  // offline fixtures: reserved names keep the full hostname (existing two-host fixtures stay two witnesses)
  assert.notEqual(rpcProviderKey("https://a.example.invalid/K"), rpcProviderKey("https://b.example.invalid/K"));
  assert.notEqual(rpcProviderKey("https://rpc.live.invalid/K"), rpcProviderKey("https://rpc2.live.invalid/K"));
  assert.notEqual(rpcProviderKey("https://rpc.test"), rpcProviderKey("https://rpcb.test"));
  assert.notEqual(rpcProviderKey("https://a.example.com/"), rpcProviderKey("https://b.example.com/"));
  assert.equal(rpcProviderKey("https://ONE.example.invalid/K2"), rpcProviderKey("https://one.example.invalid/K1"));
  assert.equal(rpcProviderKey("http://localhost:8545"), "127.0.0.1", "localhost is loopback (w69 IP-literal rule)");
  assert.equal(rpcProviderKey("not a url"), null);
});

test("r7 P1-1 armed preflight: two subdomains of one provider are ONE host (read and scan lists); two providers, IP literals and fixture names stay two", () => {
  const armed = (id, urls) => ({ chains: new Map([[id, { chainId: id, readRpcUrls: urls }]]) });
  const qn = ["https://shy-clean-valley.avax-mainnet.quiknode.pro/TOKEN_A/", "https://bold-quiet-river.avax-mainnet.quiknode.pro/TOKEN_B/"];
  assert.match(armedChainRpcHostProblems(armed(43114, qn))[0], /^ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 43114: 1 distinct read RPC host\(s\)/);
  assert.match(armedChainRpcHostProblems(armed(1, ["https://eth-mainnet.g.alchemy.com/v2/K", "https://eth-us-east.g.alchemy.com/v2/K"]))[0], /ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 1: 1 distinct/);
  assert.deepEqual(armedChainRpcHostProblems(armed(43114, [qn[0], "https://avax-mainnet.g.alchemy.com/v2/K"])), []);
  assert.deepEqual(armedChainRpcHostProblems(armed(1, ["http://10.0.0.1:8545", "http://10.0.0.2:8545"])), []);
  assert.deepEqual(armedChainRpcHostProblems(armed(1, ["https://rpc.live.invalid/K1", "https://rpc2.live.invalid/K2"])), []);
  const scan = (eth) => armedChainScanHostProblems(armed(1, []), { ethRpcUrls: eth, baseRpcUrls: [] });
  assert.match(scan(["https://nd-1.p2pify.com/K", "https://nd-2.p2pify.com/K"])[0], /^ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 1 distinct scan RPC host\(s\)/);
  assert.match(scan(["https://rpc.ankr.com/eth/K", "https://premium.ankr.com/eth/K"])[0], /ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS/);
  assert.deepEqual(scan(["https://rpc.ankr.com/eth/K", "https://mainnet.infura.io/v3/K"]), []);
});

/** The reviewer's POC_1: an armed Avalanche (2 s blocks) keeper with a non-expiring sequencer submit mode. */
async function avaxSequencerMain({ readUrls, headOf }) {
  const SEQ = "https://api.avax.network/ext/bc/C/rpc";
  const rawSent = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url === SEQ && body.method === "eth_sendRawTransaction") {
      const signed = S.parseSignedEip1559(body.params[0]);
      rawSent.push(signed.hash);
      return reply(body, { result: signed.hash }, httpDate(T));
    }
    const head = headOf(url);
    if (!head) throw new Error(`fixture: unexpected ${url}`);
    return nodeReply(body, { chain: 43114, hash: hashOf(`avax-${head.number}`), usd: 30, estimateGas: 85_000, onCall: () => "0x", ...head }, httpDate(T));
  };
  const dir = tempDir("r7-poc1-");
  resetFailoverHealth();
  try {
    const out = [];
    const errs = [];
    const env = {
      KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: writeKeyFile(dir), KEEPER_LIVE_CHAIN_IDS: "43114",
      KEEPER_LIVE_RPC_URLS_43114: readUrls.join(","), KEEPER_SEQUENCER_URLS_43114: SEQ,
      KEEPER_MAX_FEE_GWEI_43114: "100", KEEPER_MAX_PRIORITY_GWEI_43114: "50", KEEPER_MAX_TX_COST_ETH_43114: "0.05", KEEPER_MIN_GAS_ETH_43114: "0.01",
      KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_CASCADE_LIVE_PLANS: "1",
      KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 43114, to: COMET, selector: ABSORB_SEL, maxValueWei: "0" }]),
      KEEPER_NATIVE_USD_43114: "30", // review round 2: an armed non-ETH-gas chain prices its own gas token (AVAX)
      KEEPER_STATE_DIR: path.join(dir, "state"),
    };
    const cascade = {
      baseFeeWei: 25n * GWEI,
      pricedAtBlock: 90n,
      pricedAtBlockHash: hashOf("avax-90"), // W68 scan price trust: the hash of block 90 on the signer hosts' chain
      candidates: {
        compoundV3: [{
          id: "avax-comet-90",
          input: {
            comet: {
              address: COMET, basePrice: E8, baseScale: E6, storeFrontPriceFactor: WAD / 2n, reserves: 5_000_000n * E6, targetReserves: 20_000_000n * E6,
              assets: [{ asset: "WAVAX", price: 30n * E8, scale: WAD, liquidationFactor: 930_000_000_000_000_000n, collateralReserves: 0n, pools: [{ kind: "V2", id: "p", reserveIn: 200_000n * WAD, reserveOut: 6_000_000n * E6, feeBps: 30n }] }],
            },
            borrowers: [{ account: "0xA1", isLiquidatable: true, debtBase: 280n * E6, collateral: { WAVAX: 10n * WAD } }],
            lenders: [{ id: "BALANCER", capacity: 1_000_000n * E6 }],
            absorber: "0xKEEPER", executor: "0xEXEC", baseUnitsPerEth: 30n * E6, gasPriceWei: 25n * GWEI, minNetProfitBase: 5n * E6,
          },
          livePlan: { chainId: 43114, kind: "EOA", to: COMET, data: `${ABSORB_SEL}${"0".repeat(64)}`, value: 0n },
        }],
      },
    };
    const code = await runKeeperMain(["--once"], env, {
      now: () => T * 1_000, cascade, stdout: { write: (s) => out.push(s) }, stderr: { write: (s) => errs.push(s) },
      live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
    });
    const text = out.join("");
    return { code, rawSent: rawSent.length, doc: text ? JSON.parse(text) : null, stderr: errs.join("") };
  } finally {
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("r7 P1-1 repro POC_1 via main(): two subdomains of ONE provider lagging 10 blocks on a non-expiring sequencer -> ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS, 0 raw transactions (reviewer: preflight passed, 1 raw tx priced 10 blocks stale)", async () => {
  const QN_1 = "https://shy-clean-valley.avax-mainnet.quiknode.pro/TOKEN_A/";
  const QN_2 = "https://bold-quiet-river.avax-mainnet.quiknode.pro/TOKEN_B/";
  const r = await avaxSequencerMain({ readUrls: [QN_1, QN_2], headOf: () => ({ number: 90, timestamp: T - 20 }) });
  assert.equal(r.code, 2);
  assert.equal(r.rawSent, 0);
  assert.match(r.stderr, /LIVE_ARMED_REFUSED: armed preflight failed: ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 43114: 1 distinct/);
  assert.ok(!r.stderr.includes("TOKEN_A") && !r.stderr.includes("TOKEN_B"), "no URL secret in the refusal");
});

test("r7 P1-1 controls via main(): a second PROVIDER on the live tip catches the lag (SCAN_SIGNER_HEAD_DRIFT, 0 raw tx); two providers on the plan's own head broadcast once", async () => {
  const QN = "https://shy-clean-valley.avax-mainnet.quiknode.pro/TOKEN_A/";
  const ALC = "https://avax-mainnet.g.alchemy.com/v2/TOKEN_C";
  const lag = await avaxSequencerMain({ readUrls: [QN, ALC], headOf: (u) => (u === QN ? { number: 90, timestamp: T - 20 } : u === ALC ? { number: 100, timestamp: T } : null) });
  assert.equal(lag.rawSent, 0);
  assert.equal(lag.doc?.liveExecution?.headDriftRefusal?.reason, "SCAN_SIGNER_HEAD_DRIFT");
  const ok = await avaxSequencerMain({ readUrls: [QN, ALC], headOf: (u) => (u === QN || u === ALC ? { number: 90, timestamp: T } : null) });
  assert.equal(ok.code, 0);
  assert.equal(ok.rawSent, 1, "healthy control: one raw transaction");
});

/** A chain whose head moves with `st`; `perUrl` overrides one URL's head. */
function movingChain({ date = false } = {}) {
  const st = { number: 100, timestamp: T, perUrl: new Map() };
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const n = st.perUrl.get(url) ?? { number: st.number, timestamp: st.timestamp };
    return nodeReply(body, { number: n.number, hash: hashOf(`m-${n.number}-${n.timestamp}`), timestamp: n.timestamp }, date ? httpDate(n.timestamp) : null);
  };
  return { st, fetchImpl };
}

test("r7 P1-1 failover: two subdomains of ONE provider (no Date) do not corroborate a head the anchor calls future (stays FUTURE_HEAD_ANCHOR); two providers do (HOSTS)", async () => {
  const run = async (urls) => {
    const net = movingChain();
    const health = new Map();
    let wall = T;
    let mono = 0;
    const mk = () => makeFailoverEvmRpc(urls, { expectedChainId: 1, fetchImpl: net.fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
    await touch(await openScan(mk(), { expectedChainId: 1 }));
    // a 50 s pause: chain and wall clock +50 s, monotonic +0.1 s
    net.st.number = 104;
    net.st.timestamp = T + 50;
    wall = T + 50;
    mono = 100;
    const s = await openScan(mk(), { expectedChainId: 1 });
    return [s.staleReason, s.headEvidence.anchorFutureOverride];
  };
  assert.deepEqual(await run(["https://a.base.quiknode.pro/K1/", "https://b.base.quiknode.pro/K2/"]), ["FUTURE_HEAD_ANCHOR", null]);
  assert.deepEqual(await run(["https://a.base.quiknode.pro/K1/", "https://base-mainnet.g.alchemy.com/v2/K"]), [null, "HOSTS"]);
});

// =====================================================================================================================
// P1-2a: a forked / future head never poisons the floor or the anchor
// =====================================================================================================================
test("r7 P1-2a repro POC_2A (failover): two PROVIDERS glitch to a +24 h fork for one cycle while a third (no Date) is honest -> the honest head is chosen and admitted; the floor is never raised to the fork (reviewer: fork won via HOSTS, attested, permanent HEAD_REGRESSED)", async () => {
  const A = "https://fork-a.example.invalid/K";
  const B = "https://fork-b.example.invalid/K";
  const H = "https://honest.example.invalid/K";
  let glitch = false;
  let wall = T;
  let mono = 0;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (glitch && (url === A || url === B)) return nodeReply(body, FORK_HEAD, null);
    return nodeReply(body, honestAt(wall), null);
  };
  const health = new Map();
  const mk = () => makeFailoverEvmRpc([A, B, H], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const s1 = await openScan(mk(), { expectedChainId: 1 });
  assert.equal(s1.staleReason, null);
  await touch(s1);
  glitch = true;
  wall = T + 12;
  mono = 12_000;
  const s2 = await openScan(mk(), { expectedChainId: 1 });
  assert.equal(s2.block.number, 21_000_001n, "the honest head is chosen");
  assert.deepEqual([s2.staleReason, s2.headEvidence.anchorFutureOverride], [null, null]);
  await touch(s2);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_001n, "the fork never raised the floor");
  glitch = false;
  wall = T + 200;
  mono = 200_000;
  const s3 = await openScan(mk(), { expectedChainId: 1 });
  assert.deepEqual([s3.staleReason, s3.anchorBlocked], [null, null], "every honest cycle after the glitch is admitted");
});

test("r7 P1-2a openScan: a head the wall clock calls future while the anchor's RAW verdict also did (override HOSTS) is withheld and never attested; wall-clock-only future still gets its one attestation batch", async () => {
  const fakeScan = (headEvidence) => {
    const calls = { attest: 0, withheld: 0 };
    const scan = {
      block: { number: 22_000_000n, hash: FORK_HEAD.hash, timestamp: BigInt(T + 86_400), baseFeePerGas: 25n * GWEI },
      endpoint: "fixture",
      nowS: T,
      headEvidence,
      attested: false,
      attestHead: async () => { calls.attest += 1; },
      withholdEvidence: () => { calls.withheld += 1; },
      reportStaleHead: () => {},
      reportAnchorVerdict: () => null,
    };
    return { calls, rpc: { beginScan: async () => scan } };
  };
  const both = fakeScan({ anchorLeadS: 86_388, anchorAgeS: -86_388, anchorFutureOverride: "HOSTS", anchorStaleOverride: null, regressed: false, httpDateS: null });
  const s = await openScan(both.rpc, { expectedChainId: 1 });
  assert.equal(s.staleReason, "FUTURE_BLOCK_TIMESTAMP");
  assert.deepEqual(both.calls, { attest: 0, withheld: 1 });
  // control: no anchor yet (only this PC's wall clock objects; it may be slow) -> one attestation batch, not withheld
  const wallOnly = fakeScan({ anchorLeadS: null, anchorAgeS: null, anchorFutureOverride: null, anchorStaleOverride: null, regressed: false, httpDateS: null });
  const c = await openScan(wallOnly.rpc, { expectedChainId: 1 });
  assert.equal(c.staleReason, "FUTURE_BLOCK_TIMESTAMP");
  assert.deepEqual(wallOnly.calls, { attest: 1, withheld: 0 });
});

test("r7 P1-2a repro POC_2B (failover, cold start): a Date-less backup serving a +24 h fork next to an honest host whose current Date the wall clock agrees with -> the honest head is chosen; the floor stays honest (reviewer: fork chosen, floor 22,000,000)", async () => {
  const H = "https://mainnet.infura.io/v3/K1";
  const F = "https://rpc.ankr.com/eth/K2";
  let wall = T;
  let mono = 0;
  let forked = true;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (forked && url === F) return nodeReply(body, FORK_HEAD, null);
    return nodeReply(body, honestAt(wall), httpDate(wall));
  };
  const health = new Map();
  const mk = () => makeFailoverEvmRpc([H, F], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const s1 = await openScan(mk(), { expectedChainId: 1 });
  assert.deepEqual([s1.block.number, s1.staleReason], [21_000_000n, null]);
  await touch(s1);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_000n);
  forked = false;
  wall = T + 200;
  mono = 200_000;
  const s2 = await openScan(mk(), { expectedChainId: 1 });
  assert.deepEqual([s2.staleReason, s2.anchorBlocked], [null, null]);
});

// =====================================================================================================================
// P1-2b: a poisoned floor is never a silent wedge
// =====================================================================================================================
test("r7 P1-2b failover: a floor poisoned by a lone Date-less fork at cold start refuses honest heads HEAD_REGRESSED and REPORTS it (anchorBlocked); a regressed head the wall clock also calls stale is not reported as a wedge", async () => {
  const F = "https://backup.example.invalid/K";
  const H = "https://honest.example.invalid/K";
  let wall = T;
  let mono = 0;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    return url === F ? nodeReply(body, FORK_HEAD, null) : nodeReply(body, honestAt(wall), httpDate(wall));
  };
  const health = new Map();
  const mk = (u) => makeFailoverEvmRpc([u], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const f = await openScan(mk(F), { expectedChainId: 1 });
  assert.equal(f.staleReason, "FUTURE_BLOCK_TIMESTAMP");
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 22_000_000n, "stated residual: a lone Date-less host at cold start is the wall clock's word only (it may be slow)");
  wall = T + 12;
  mono = 12_000;
  const s = await openScan(mk(H), { expectedChainId: 1 });
  assert.equal(s.staleReason, "HEAD_REGRESSED");
  assert.deepEqual([s.anchorBlocked?.reason, s.anchorBlocked?.sinceMs], ["HEAD_REGRESSED", (T + 12) * 1_000]);
  // a regressed AND wall-clock-stale head (a lagging endpoint, not a wedge) is refused but not reported
  const stale = { number: 21_000_000, hash: hashOf("stale"), timestamp: T - 60 };
  const lag = makeFailoverEvmRpc(["https://lagging.example.invalid/K"], { expectedChainId: 1, fetchImpl: async (url, init) => nodeReply(JSON.parse(init.body), stale, null), health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  const l = await openScan(lag, { expectedChainId: 1 });
  assert.deepEqual([l.staleReason, l.anchorBlocked], ["HEAD_REGRESSED", null]);
});

test("r7 P1-2b repro (keeper status): after a poisoned floor every honest cycle is HEAD_REGRESSED -> healthy=false, HEAD_ANCHOR_BLOCKED, heartbeat_ms frozen; fleet_supervisor's readHeartbeat ages it past 120 s (reviewer: healthy=true, age 0, never restarted)", async () => {
  const URL_ONE = "https://backup.example.invalid/K";
  let forked = true;
  let wallMs = T * 1_000;
  let monoMs = 0;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const ts = Math.floor(wallMs / 1_000);
    return forked ? nodeReply(body, FORK_HEAD, null) : nodeReply(body, honestAt(ts), httpDate(ts));
  };
  const dir = tempDir("r7-status-");
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  resetFailoverHealth();
  try {
    const config = loadRunnerConfig({
      KEEPER_ETH_RPC_URLS: URL_ONE, KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_ETH_USD_FEED: FEED,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([POOL]),
    }, { stateDir: dir });
    config.o1LatencyDir = null;
    const breaker = breakerOk();
    const cycle = () => runKeeperCycle({ config, breaker, now: () => wallMs, monotonicNow: () => monoMs });
    const c1 = await cycle();
    assert.equal(c1.ethUsdOracle.ethereum.reason, "ORACLE_HEAD_FUTURE_BLOCK_TIMESTAMP");
    forked = false;
    wallMs = (T + 12) * 1_000;
    monoMs = 12_000;
    const c2 = await cycle();
    assert.equal(c2.ethUsdOracle.ethereum.reason, "ORACLE_HEAD_HEAD_REGRESSED");
    assert.equal(c2.healthy, false);
    assert.deepEqual(c2.unhealthyReasons, ["HEAD_ANCHOR_BLOCKED"]);
    assert.deepEqual([c2.headEvidence.anchorBlocked["1"].reason, c2.headEvidence.anchorBlocked["1"].sinceMs], ["HEAD_REGRESSED", (T + 12) * 1_000]);
    assert.equal(c2.heartbeat_ms, (T + 12) * 1_000);
    wallMs = (T + 200) * 1_000;
    monoMs = 200_000;
    const c3 = await cycle();
    assert.deepEqual([c3.healthy, c3.heartbeat_ms], [false, (T + 12) * 1_000]);
    const hb = readHeartbeat(path.join(dir, "keeper_status.json"), wallMs);
    assert.deepEqual([hb.ok, hb.source, hb.age_ms], [true, "heartbeat_ms", 188_000]);
    assert.ok(hb.age_ms > 120_000, "past the supervisor's default heartbeatStaleMs: its deadman restarts the keeper (the floor is process memory)");
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =====================================================================================================================
// r8 P1-1: a warm scan asks the other providers whenever ANY future check (Date, anchor, wall clock) doubts the head
// =====================================================================================================================
test("r8 P1-1 warm scan: the active endpoint glitches to a +30 s fork for one cycle (inside the anchor's 45 s lead) while a second provider is honest with a current Date -> the second provider is asked, the honest head is chosen and the floor never rises (reviewer: other provider never asked, fork attested, HEAD_REGRESSED until deadman)", async () => {
  const A = "https://active.example.invalid/K";
  const H = "https://honest.example.invalid/K";
  let glitch = false;
  let wall = T;
  let mono = 0;
  const asked = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_getBlockByNumber") asked.push(url);
    if (glitch && url === A) {
      const fork = { number: 21_000_050, hash: hashOf("fork-30s"), timestamp: wall + 30 };
      return nodeReply(body, fork, null);
    }
    return nodeReply(body, honestAt(wall), url === H ? httpDate(wall) : null);
  };
  const health = new Map();
  const mk = () => makeFailoverEvmRpc([A, H], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => wall * 1_000, monotonicNow: () => mono });
  resetFailoverHealth();
  const s1 = await openScan(mk(), { expectedChainId: 1 });
  assert.equal(s1.staleReason, null);
  await touch(s1);
  // warm control: a healthy warm cycle asks only the active endpoint (no extra request)
  wall = T + 6;
  mono = 6_000;
  asked.length = 0;
  const s1b = await openScan(mk(), { expectedChainId: 1 });
  assert.equal(s1b.staleReason, null);
  await touch(s1b);
  assert.deepEqual([...new Set(asked)], [A], "healthy warm cycle: only the active endpoint is asked");
  glitch = true;
  wall = T + 12;
  mono = 12_000;
  asked.length = 0;
  const s2 = await openScan(mk(), { expectedChainId: 1 });
  assert.ok(asked.includes(H), "the second provider is asked when the wall clock puts the active head in the future");
  assert.equal(s2.block.number, 21_000_001n, "the honest head is chosen");
  assert.equal(s2.staleReason, null);
  await touch(s2);
  assert.equal(health.get(headEvidenceKey(1)).maxNumber, 21_000_001n, "the fork never raised the floor");
  glitch = false;
  wall = T + 30;
  mono = 30_000;
  const s3 = await openScan(mk(), { expectedChainId: 1 });
  assert.deepEqual([s3.staleReason, s3.anchorBlocked], [null, null], "the next honest cycle is admitted");
  resetFailoverHealth();
});

// =====================================================================================================================
// r9: a refused wall-future fork never raises the floor, with or without the honest host's Date, and even when the
// anchor alone would call it current (PC clock a few seconds slow)
// =====================================================================================================================
async function r9Fork({ honestDate, pcSlowS = 0, forkLeadS = 30 }) {
  const A = "https://rpc.ankr.com/eth/K1";
  const H = "https://mainnet.infura.io/v3/K2";
  let glitch = false;
  let utc = T;
  let mono = 0;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    if (glitch && url === A) return nodeReply(body, { number: 22_000_000, hash: hashOf(`fork-${forkLeadS}`), timestamp: utc + forkLeadS }, null);
    return nodeReply(body, honestAt(utc), url === H && honestDate ? httpDate(utc) : null);
  };
  const health = new Map();
  const mk = () => makeFailoverEvmRpc([A, H], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => (utc - pcSlowS) * 1_000, monotonicNow: () => mono });
  resetFailoverHealth();
  const step = async (dt) => { utc += dt; mono += dt * 1_000; const s = await openScan(mk(), { expectedChainId: 1 }); await touch(s); return s; };
  const s1 = await openScan(mk(), { expectedChainId: 1 });
  await touch(s1);
  await step(12);
  glitch = true;
  const s2 = await step(12);
  const floorAfterS2 = health.get(headEvidenceKey(1)).maxNumber;
  glitch = false;
  const s3 = await step(12);
  resetFailoverHealth();
  return { s2Block: s2.block.number, floorAfterS2, s3Stale: s3.staleReason, s3Blocked: s3.anchorBlocked };
}

test("r9 P1-1: a +30 s fork on the active endpoint while the honest provider sends NO Date is refused and never raises the floor; the next honest cycle is admitted (reviewer: fork chosen and attested, HEAD_REGRESSED until deadman)", async () => {
  const r = await r9Fork({ honestDate: false });
  assert.ok(r.floorAfterS2 < 22_000_000n, `floor ${r.floorAfterS2}`);
  assert.deepEqual([r.s3Stale, r.s3Blocked], [null, null]);
});

test("r9 P1-2: PC clock 8 s slow (healthy), a fork wall-future but anchor-current is never attested; the next honest cycle is admitted (reviewer: honest provider never asked, floor poisoned)", async () => {
  for (const honestDate of [true, false]) {
    const r = await r9Fork({ honestDate, pcSlowS: 8, forkLeadS: 12 });
    assert.ok(r.floorAfterS2 < 22_000_000n, `Date=${honestDate}: floor ${r.floorAfterS2}`);
    assert.deepEqual([r.s3Stale, r.s3Blocked], [null, null], `Date=${honestDate}`);
  }
});

test("r9b: a cold-start fork 20 s ahead (no Date anywhere) cannot record a wall skew that later switches off the fork check; a +30 s one-cycle fork afterwards is not attested and honest cycles stay admitted (independent review: anchorWallSkewS poisoned, 1,499 honest cycles refused over ~2.5 h)", async () => {
  const A = "https://rpc.ankr.com/eth/K1";
  const H = "https://mainnet.infura.io/v3/K2";
  let forkLead = 20;
  let utc = T;
  let mono = 0;
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const h = honestAt(Math.floor(utc));
    if (forkLead !== null && url === A) return nodeReply(body, { number: h.number + Math.ceil(forkLead / 12), hash: hashOf(`fork-${utc}-${forkLead}`), timestamp: Math.floor(utc) + forkLead }, null);
    return nodeReply(body, h, null);
  };
  const health = new Map();
  const mk = () => makeFailoverEvmRpc([A, H], { expectedChainId: 1, fetchImpl, health, retries: 0, now: () => utc * 1_000, monotonicNow: () => mono });
  resetFailoverHealth();
  const cycle = async () => { const s = await openScan(mk(), { expectedChainId: 1 }); await touch(s); return s; };
  const step = async (dt) => { utc += dt; mono += dt * 1_000; return cycle(); };
  await cycle(); // cold start: the active endpoint serves a +20 s fork
  forkLead = null;
  for (let i = 0; i < 40; i++) await step(3);
  utc += 3; mono += 3_000;
  forkLead = 30; // ONE cycle
  await cycle();
  forkLead = null;
  let refused = 0;
  for (let i = 0; i < 40; i++) if ((await step(3)).staleReason !== null) refused += 1;
  resetFailoverHealth();
  assert.equal(refused, 0, `${refused}/40 honest cycles refused after the glitch`);
});
