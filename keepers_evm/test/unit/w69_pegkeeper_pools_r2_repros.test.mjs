/**
 * W69 round 2 — PR #776 cross-vendor review (Gemini, REQUEST_CHANGES) repros, ported. Each one passed (wrongly) on
 * a306d552 and must fail closed now:
 *   P1-1 malformed PegKeeper rows (file AND KEEPER_PEGKEEPER_POOLS_JSON) load, scan and silently shrink the signer's
 *        allowlist instead of refusing: [null], [{}], a non-address, the zero address, decimals -5,
 *        rewardTokenPriceUsd "not_a_number", a bad EIP-55 checksum (the scanner took it, the policy dropped it), a
 *        missing or bad lpTokenAddress (the armed plan lost its realised-reward probe).
 *   P1-2 a tampered or attacker-pointed row widens the armed policy: an injected fake PegKeeper with decimals 0 and a
 *        $1,000 reward price signed and broadcast a ~0.05 ETH bid for a 1-wei reward; tampered decimals / price on a
 *        REAL PegKeeper overbid the same way; update() was granted on every armed chain (8453 too); a symlinked file
 *        was followed.
 * Only exports that already existed on a306d552 are used here (the new ones are tested in w69_pegkeeper_membership).
 * Offline: in-memory chain + relays (live_harness), throwaway keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import { CHAINLINK_ETH_USD_MAINNET, loadRunnerConfig, main, resolveKeeperTargetFiles } from "../../keeper_runner.mjs";
import { MULTICALL3_ADDRESS, encodeDynamicBytes, makeEvmRpc, padBool, padUint256 } from "../../evm_rpc.mjs";
import { attestingFetch, signerSeesScan } from "./attested_multicall_fixture.mjs";
import { GWEI, RPC_URL, RPC_URL_B, armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";
import { PK_POLICY, PK_SELECTORS, lpTokenFor, pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const COMMITTED = JSON.parse(fs.readFileSync(path.join(HERE, "..", "..", "targets", "pegkeeper_pools.json"), "utf8"));
const WAD = 10n ** 18n;
const UPDATE = S.POLICY_SELECTORS.pegKeeperUpdate;
const GOOD = { id: "pk-ok", address: "0x1111111111111111111111111111111111111111", decimals: 18, rewardTokenPriceUsd: "1", lpTokenAddress: "0x2222222222222222222222222222222222222222" };
const FAKE = "0xdeadbeef00000000000000000000000000000001";
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-pk-r2-"));
let n = 0;
const writeRows = (rows) => {
  const p = path.join(dir, `pools-${n++}.json`);
  fs.writeFileSync(p, typeof rows === "string" ? rows : JSON.stringify(rows));
  return p;
};
const updateKeys = (policy) => [...policy.rules.keys()].filter((k) => k.endsWith(`|${UPDATE}`)).sort();
const policyOf = (env, chains = [1]) => S.buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map(chains.map((c) => [c, { chainId: c }])) }, env });

/** A checksummed address with one letter's case flipped: hex-valid, EIP-55-invalid. */
function badChecksum(address) {
  const good = S.toChecksumAddress(address);
  const i = [...good].findIndex((c, k) => k > 1 && /[a-fA-F]/.test(c));
  const c = good[i];
  return `${good.slice(0, i)}${c === c.toUpperCase() ? c.toLowerCase() : c.toUpperCase()}${good.slice(i + 1)}`;
}

const MALFORMED = {
  "null row": [null],
  "empty row": [{}],
  "array row": [[GOOD.address]],
  "string row": [GOOD.address],
  "non-address": [{ ...GOOD, address: "0xNOT_AN_ADDRESS" }],
  "zero address": [{ ...GOOD, address: "0x0000000000000000000000000000000000000000" }],
  "bad EIP-55 checksum": [{ ...GOOD, address: badChecksum(COMMITTED[0].address) }],
  "decimals -5": [{ ...GOOD, decimals: -5 }],
  "decimals 0": [{ ...GOOD, decimals: 0 }],
  "decimals 6": [{ ...GOOD, decimals: 6 }],
  "decimals \"18\" (string)": [{ ...GOOD, decimals: "18" }],
  "price not_a_number": [{ ...GOOD, rewardTokenPriceUsd: "not_a_number" }],
  "price 1000": [{ ...GOOD, rewardTokenPriceUsd: "1000" }],
  "price 2.000000000000000001": [{ ...GOOD, rewardTokenPriceUsd: "2.000000000000000001" }],
  "price 0": [{ ...GOOD, rewardTokenPriceUsd: "0" }],
  "price -1": [{ ...GOOD, rewardTokenPriceUsd: "-1" }],
  "raw rewardTokenPriceUsdWad": [{ ...GOOD, rewardTokenPriceUsdWad: "1000000000000000000000" }],
  "estimateCallerProfitSelector": [{ ...GOOD, estimateCallerProfitSelector: "0x12345678" }],
  "per-row beneficiary": [{ ...GOOD, beneficiary: "0x3333333333333333333333333333333333333333" }],
  "unknown key": [{ ...GOOD, chainId: 8453 }],
  "missing lpTokenAddress": [{ id: GOOD.id, address: GOOD.address, decimals: 18, rewardTokenPriceUsd: "1" }],
  "lpTokenAddress 0xBAD_LP": [{ ...GOOD, lpTokenAddress: "0xBAD_LP" }],
  "lpTokenAddress zero": [{ ...GOOD, lpTokenAddress: "0x0000000000000000000000000000000000000000" }],
  "lpTokenAddress == address": [{ ...GOOD, lpTokenAddress: GOOD.address }],
  "lpTokenAddress bad checksum": [{ ...GOOD, lpTokenAddress: badChecksum(COMMITTED[0].lpTokenAddress) }],
  "actionDelayS 0": [{ ...GOOD, actionDelayS: 0 }],
  "actionDelayS 1.5": [{ ...GOOD, actionDelayS: 1.5 }],
  "actionDelayS -900": [{ ...GOOD, actionDelayS: -900 }],
  "duplicate address": [GOOD, { ...GOOD, id: "pk-dup", address: GOOD.address.toUpperCase().replace("0X", "0x") }],
};

test("P1-1: every malformed row is refused CONFIG_INVALID by the file loader, the KEEPER_PEGKEEPER_POOLS_JSON loader and the call policy (never skipped)", () => {
  for (const [what, rows] of Object.entries(MALFORMED)) {
    assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: writeRows(rows) }), /CONFIG_INVALID/, `file: ${what}`);
    const json = JSON.stringify(rows);
    assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_JSON: json }), /CONFIG_INVALID/, `json resolver: ${what}`);
    assert.throws(() => loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_PEGKEEPER_POOLS_JSON: json }), /CONFIG_INVALID/, `scan config: ${what}`);
    assert.throws(() => policyOf({ KEEPER_PEGKEEPER_POOLS_JSON: json }), /CALL_POLICY_INVALID/, `call policy: ${what}`);
  }
});

test("P1-1: main(--once) exits 2 before any I/O on a malformed pools file (disarmed and armed: no RPC, no live session, no signer lock)", async () => {
  for (const what of ["null row", "non-address", "decimals -5", "price not_a_number", "bad EIP-55 checksum", "missing lpTokenAddress", "lpTokenAddress 0xBAD_LP"]) {
    const file = writeRows(MALFORMED[what]);
    let io = 0;
    let err = "";
    const deps = {
      stdout: { write: () => {} }, stderr: { write: (s) => { err += s; } },
      ethRpc: { call: () => { io += 1; throw new Error("no I/O expected"); } },
      live: { fetchImpl: async () => { io += 1; throw new Error("no I/O expected"); }, lockDir: path.join(dir, "locks") },
    };
    assert.equal(await main(["--once"], { KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_ETH_RPC_URLS: "https://scan.invalid", KEEPER_PEGKEEPER_POOLS_FILE: file }, deps), 2, `disarmed: ${what}`);
    assert.match(err, /refused: CONFIG_INVALID/, what);
    const keyFile = writeKeyFile(fs.mkdtempSync(path.join(dir, "k-")));
    const armed = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: path.join(dir, "armed"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_PEGKEEPER_POOLS_FILE: file } });
    assert.equal(await main(["--once"], armed, deps), 2, `armed: ${what}`);
    assert.equal(io, 0, `no I/O: ${what}`);
    assert.deepEqual(fs.existsSync(path.join(dir, "locks")) ? fs.readdirSync(path.join(dir, "locks")) : [], [], `no signer lock: ${what}`);
  }
});

test("P1-1: a valid EIP-55 mixed-case row is normalised identically for the scanner and the signer policy", () => {
  const rows = [{ ...COMMITTED[0], address: S.toChecksumAddress(COMMITTED[0].address), lpTokenAddress: S.toChecksumAddress(COMMITTED[0].lpTokenAddress) }];
  const env = resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: writeRows(rows) });
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, ...env });
  assert.equal(config.pegKeeper.pools[0].address, COMMITTED[0].address);
  assert.equal(config.pegKeeper.pools[0].lpTokenAddress, COMMITTED[0].lpTokenAddress);
  assert.deepEqual(updateKeys(policyOf(env)), [`1|${COMMITTED[0].address}|${UPDATE}`]);
  // same rows through KEEPER_PEGKEEPER_POOLS_JSON: same normal form
  const viaJson = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(rows) });
  assert.deepEqual(viaJson.pegKeeper.pools, config.pegKeeper.pools);
});

test("P1-2: tampered decimals / price on a REAL PegKeeper row (the committed file) are refused before any I/O", () => {
  assert.ok(COMMITTED.length >= 1);
  for (const tamper of [{ decimals: 0 }, { decimals: 6 }, { decimals: 36 }, { rewardTokenPriceUsd: "1000" }, { rewardTokenPriceUsd: "2.5" }, { rewardTokenPriceUsdWad: "1000000000000000000000" }]) {
    const rows = COMMITTED.map((r, i) => (i === 0 ? { ...r, ...tamper } : r));
    assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: writeRows(rows) }), /CONFIG_INVALID/, JSON.stringify(tamper));
    assert.throws(() => policyOf({ KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(rows) }), /CALL_POLICY_INVALID/, JSON.stringify(tamper));
  }
});

test("P1-2: PegKeeperV2.update() is granted on chain 1 only, even when the session is armed on 1 and 8453 (or 8453 alone)", () => {
  const env = { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([GOOD]) };
  assert.deepEqual(updateKeys(policyOf(env, [1, 8453])), [`1|${GOOD.address}|${UPDATE}`]);
  assert.deepEqual(updateKeys(policyOf(env, [8453])), []);
  assert.deepEqual(updateKeys(policyOf(env, [1, 8453, 42161])), [`1|${GOOD.address}|${UPDATE}`]);
});

test("P1-2: a symlinked pools file is refused (never followed)", () => {
  const real = writeRows([GOOD]);
  const link = path.join(dir, "pools-link.json");
  let made = "file symlink";
  try {
    fs.symlinkSync(real, link, "file");
  } catch (err) {
    // Windows without the symlink privilege: a directory junction is still a reparse point lstat reports as a link
    if (err.code !== "EPERM") throw err;
    const sub = fs.mkdtempSync(path.join(dir, "junction-target-"));
    fs.writeFileSync(path.join(sub, "pools.json"), JSON.stringify([GOOD]));
    fs.symlinkSync(sub, link, "junction");
    made = "junction";
  }
  assert.ok(fs.lstatSync(link).isSymbolicLink(), made);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: link }), /CONFIG_INVALID: .*symlink/, made);
  assert.throws(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: dir }), /CONFIG_INVALID: .*regular file/, "a directory");
  assert.doesNotThrow(() => resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: real }));
});

test("the committed, generated pegkeeper_pools.json satisfies the strict validation (every row carries its LP token)", () => {
  const env = resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: path.join(HERE, "..", "..", "targets", "pegkeeper_pools.json") });
  assert.deepEqual(JSON.parse(env.KEEPER_PEGKEEPER_POOLS_JSON), COMMITTED);
  for (const r of COMMITTED) {
    assert.equal(r.decimals, 18);
    assert.equal(r.rewardTokenPriceUsd, "1");
    assert.ok(S.isValidAddress(r.lpTokenAddress) && r.lpTokenAddress !== r.address);
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Armed end to end (main --once): the reviewer's injected fake PegKeeper
// ---------------------------------------------------------------------------------------------------------------
const BLOCK_TS = 1_700_050_000n;
function encodeAggregate3Output(results) {
  const tuples = results.map(({ success, returnData }) => padBool(success) + padUint256(64n) + encodeDynamicBytes(returnData));
  const heads = [];
  let rel = BigInt(tuples.length) * 32n;
  for (const t of tuples) {
    heads.push(padUint256(rel));
    rel += BigInt(t.length / 2);
  }
  return `0x${padUint256(32n)}${padUint256(BigInt(tuples.length))}${heads.join("")}${tuples.join("")}`;
}
/** The scan endpoint: every PegKeeper read answers `profitRaw` (estimate_caller_profit / the update() simulation). */
function scanRpc(profitRaw) {
  const url = "https://eth.example.invalid/v2/SCAN_SECRET_TOKEN";
  // W69 keepers trust: `fixture` is this scan node, for signerSeesScan (the signer hosts are on ITS chain)
  const fetchImpl = attestingFetch(async (_url, init) => {
    const body = JSON.parse(init.body);
    const ok = (result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return ok("0x1");
    if (body.method === "eth_getBlockByNumber") return ok({ number: "0x1400100", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${BLOCK_TS.toString(16)}`, baseFeePerGas: `0x${(8n * GWEI).toString(16)}`, gasLimit: "0x1c9c380" });
    if (body.method === "eth_estimateGas") return ok(`0x${(200_000n).toString(16)}`);
    if (body.method === "eth_call") {
      const tx = body.params[0];
      const to = String(tx.to).toLowerCase();
      if (to === CHAINLINK_ETH_USD_MAINNET) {
        if (tx.data === "0x313ce567") return ok(`0x${padUint256(8n)}`);
        return ok(`0x${padUint256(77n)}${padUint256(3_000_00000000n)}${padUint256(BLOCK_TS - 60n)}${padUint256(BLOCK_TS - 60n)}${padUint256(77n)}`);
      }
      if (to === MULTICALL3_ADDRESS.toLowerCase()) {
        return ok(encodeAggregate3Output([
          { success: true, returnData: `0x${padUint256(profitRaw)}` },
          { success: true, returnData: `0x${padUint256(BLOCK_TS - 1200n)}` },
          { success: true, returnData: `0x${padUint256(900n)}` },
          { success: true, returnData: `0x${padUint256(100_000n * WAD)}` },
        ]));
      }
      return ok(`0x${padUint256(profitRaw)}`);
    }
    throw new Error(`unexpected ${body.method}`);
  });
  return Object.assign(makeEvmRpc(url, { expectedChainId: 1, fetchImpl }), { fixture: { fetchImpl, url } });
}

/** Run an armed main(--once) with `rows` (as a file or JSON) against the in-memory chain; returns what happened. */
async function armedOnce({ rows, viaFile = true, profitRaw, mockOpts = {}, wrapFetch = (f) => f }) {
  const d = tempDir("apex-w69-r2-armed-");
  const mock = createMockEvm({ headNumber: 0x1400100n, baseFeeWei: 8n * GWEI, onCall: () => ({ result: `0x${padUint256(profitRaw)}` }), now: () => Number(BLOCK_TS) * 1000, ...mockOpts });
  mock.state.headHash = `0x${"ab".repeat(32)}`; // the signer hosts and the scan are on ONE chain (same base fee, same state)
  const scan = scanRpc(profitRaw);
  const stateDir = path.join(d, "state");
  const lockDir = path.join(d, "locks");
  const keyFile = writeKeyFile(d);
  const pools = viaFile ? { KEEPER_PEGKEEPER_POOLS_FILE: writeRows(rows) } : { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(rows) };
  const env = armedEnv("KEEPER", { keyFile, extra: { KEEPER_STATE_DIR: stateDir, KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", ...pools } });
  let err = "";
  try {
    const code = await main(["--once"], env, {
      ethRpc: scan, now: () => Number(BLOCK_TS) * 1000, stdout: { write: () => {} }, stderr: { write: (s) => { err += s; } },
      live: { fetchImpl: signerSeesScan(wrapFetch(mock.fetchImpl), scan.fixture), lockDir, haltFiles: [path.join(d, "GLOBAL_HALT")] },
    });
    const events = fs.existsSync(path.join(stateDir, "events.jsonl")) ? fs.readFileSync(path.join(stateDir, "events.jsonl"), "utf8") : "";
    return { code, err, mock, relays: mock.state.relayLog.length, locked: fs.existsSync(S.signerLockPath(1, mock.signer.address, lockDir)), events };
  } finally {
    fs.rmSync(d, { recursive: true, force: true });
  }
}

test("P1-2 repro (reviewer verbatim): injected fake PegKeeper, decimals 0, $1,000 reward price, 1-wei reward -> refused before any I/O, 0 bundles", async () => {
  const out = await armedOnce({ rows: [{ id: "injected", address: FAKE, decimals: 0, rewardTokenPriceUsd: "1000" }], profitRaw: 1n });
  assert.equal(out.code, 2, out.err);
  assert.match(out.err, /CONFIG_INVALID/);
  assert.equal(out.relays, 0, "nothing signed or broadcast (reviewer: a 206 gwei bundle, ~0.0495 ETH)");
  assert.deepEqual(out.mock.state.readLog, [], "no RPC read at all");
});

test("P1-2: a well-formed injected PegKeeper that the crvUSD monetary policy does not list -> PEGKEEPER_NOT_VERIFIED at armed startup, 0 bundles, lock released", async () => {
  const injected = { id: "injected", address: FAKE, decimals: 18, rewardTokenPriceUsd: "1", lpTokenAddress: lpTokenFor(FAKE) };
  for (const viaFile of [true, false]) {
    const out = await armedOnce({ rows: [injected], viaFile, profitRaw: 50n * WAD });
    assert.equal(out.code, 2, out.err);
    assert.match(out.err, /LIVE_ARMED_REFUSED: .*PEGKEEPER_NOT_VERIFIED: .*not a crvUSD monetary policy PegKeeper/);
    assert.equal(out.relays, 0);
    assert.equal(out.locked, false, "the session closed and released the signer lock");
  }
});

test("P1-2: a listed PegKeeper whose pool() is not the row's lpTokenAddress -> PEGKEEPER_NOT_VERIFIED, 0 bundles", async () => {
  const pk = "0x9999999999999999999999999999999999999993";
  const row = pegKeeperRow(pk, { id: "pk-lp" });
  const out = await armedOnce({ rows: [{ ...row, lpTokenAddress: "0x5555555555555555555555555555555555555555" }], profitRaw: 50n * WAD });
  assert.equal(out.code, 2, out.err);
  assert.match(out.err, /PEGKEEPER_NOT_VERIFIED: .*pool\(\) of .* is not its lpTokenAddress/);
  assert.equal(out.relays, 0);
});

test("P1-2: membership is proven on EVERY signer read client: a second provider that does not list the PegKeeper refuses the arm", async () => {
  const pk = "0x9999999999999999999999999999999999999994";
  const row = pegKeeperRow(pk, { id: "pk-2p" });
  const reply = (id, result) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, result }) });
  const wrapFetch = (f) => async (url, init) => {
    const body = JSON.parse(init.body);
    const data = String(body.params?.[0]?.data ?? "").toLowerCase();
    if (new URL(url).host === "rpc2.live.invalid" && body.method === "eth_call" && String(body.params[0].to).toLowerCase() === PK_POLICY && data.startsWith(PK_SELECTORS.pegKeepers)) {
      return reply(body.id, `0x${"0".repeat(64)}`); // provider B: the policy lists nothing
    }
    return f(url, init);
  };
  const out = await armedOnce({ rows: [row], profitRaw: 50n * WAD, wrapFetch });
  assert.equal(out.code, 2, out.err);
  assert.match(out.err, /PEGKEEPER_NOT_VERIFIED: read client 1: /);
  assert.equal(out.relays, 0);
});

test("control: a listed PegKeeper with its own LP token arms, logs the proof (2 read clients) and broadcasts once", async () => {
  const pk = "0x9999999999999999999999999999999999999995";
  const out = await armedOnce({ rows: [pegKeeperRow(pk, { id: "pk-good", decimals: 18, rewardTokenPriceUsd: "1" })], profitRaw: 50n * WAD });
  assert.equal(out.code, 0, out.err);
  assert.equal(out.relays > 0, true, "the verified PegKeeper's update() was sent");
  const proof = out.events.split("\n").filter(Boolean).map((l) => JSON.parse(l)).find((e) => e.event === "PEGKEEPER_MEMBERSHIP_VERIFIED");
  assert.ok(proof, out.events.slice(0, 400));
  assert.equal(proof.rows, 1);
  assert.equal(proof.clients, 2);
});

// Review r2 P2-1 (Gemini on 0d0600a0): two verified PegKeepers sharing one pool id let a SKIP row replace the ready row
// in the probe lookup, so the armed plan went out with realizedProbe undefined (a 0-LP fill settled as MINED_SUCCESS).
test("r2 P2-1: duplicate pool ids are refused, and a SKIP row can never strip a ready plan's realised-reward probe", async () => {
  const { parsePegKeeperPools } = await import("../../evm_live_signer.mjs");
  const { attachKeeperRealizedProbes } = await import("../../keeper_runner.mjs");
  const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
  const row = (n, extra = {}) => ({ address: A(0x9990 + n), lpTokenAddress: A(0x8880 + n), ...extra });
  assert.throws(() => parsePegKeeperPools([row(1, { id: "same-id" }), row(2, { id: "same-id" })]), /duplicate pool id/);
  assert.throws(() => parsePegKeeperPools([row(1, { id: "pegkeeper_1" }), row(2)]), /duplicate pool id/, "an explicit id equal to a default id");
  assert.throws(() => parsePegKeeperPools([row(1, { label: "x" }), row(2, { id: "x" })]), /duplicate pool id/);
  assert.equal(parsePegKeeperPools([row(1, { id: "a" }), row(2, { id: "b" })]).length, 2);

  const WAD = 10n ** 18n;
  const ben = A(0xbe);
  const ready = { poolId: "same-id", poolAddress: A(0x99a1), action: "SIMULATED_READY", rewardDecimals: 18, rewardTokenPriceUsdWad: WAD };
  const skip = { poolId: "same-id", poolAddress: A(0x99b2), action: "SKIP" };
  const lpTokenFor = new Map([[A(0x99a1), A(0x88a1)], [A(0x99b2), A(0x88b2)]]);
  const plans = [{ id: "curve_pegkeeper_v2:same-id", source: "curve_pegkeeper_v2", to: A(0x99a1) }];
  const out = attachKeeperRealizedProbes({ plans, keepers: { curve_pegkeeper_v2: { opportunities: [ready, skip] } }, beneficiary: ben, ethPriceUsdWad: 2_000n * WAD, lpTokenFor });
  assert.ok(out[0].realizedProbe, "the ready plan keeps its probe even when a SKIP row shares its id");
  assert.equal(out[0].realizedProbe.to, A(0x88a1), "the probe reads the plan's own PegKeeper's LP token");
  // a plan whose PegKeeper has no READY opportunity gets no probe from another row
  const other = attachKeeperRealizedProbes({ plans: [{ ...plans[0], to: A(0x99b2) }], keepers: { curve_pegkeeper_v2: { opportunities: [ready, skip] } }, beneficiary: ben, ethPriceUsdWad: 2_000n * WAD, lpTokenFor });
  assert.equal(other[0].realizedProbe, undefined);
});
