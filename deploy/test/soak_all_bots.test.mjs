/**
 * Offline test suite for deploy/soak_all_bots.mjs (Wave 26-C, Pure Lane A).
 *
 *   node --test deploy/test/soak_all_bots.test.mjs
 *
 * No test touches the public network: live-RPC behaviour is driven through an injected fetch or a loopback HTTP server
 * bound to 127.0.0.1 inside the test. Test-suite execution runs real `node --test` children, but only against tiny
 * throwaway bots written into os.tmpdir(). apex/security_audit.py scans this directory, so every secret-shaped fixture
 * is assembled at runtime with join(): no contiguous key, token or private-RPC literal exists in this source.
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import * as fleet from "../fleet_supervisor.mjs";
import * as soak from "../soak_all_bots.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SOAK = path.resolve(HERE, "..", "soak_all_bots.mjs");
const REPO_ROOT = path.resolve(HERE, "..", "..");

const j = (...parts) => parts.join("");
const test = (name, fn) => it(name, { timeout: 120_000 }, fn);

// ---------------------------------------------------------------------------------------------------------------
// Synthetic secrets (runtime-assembled)
// ---------------------------------------------------------------------------------------------------------------
const HEX64 = j("0x", "ab".repeat(32));
const PEM_HEAD = j("-----BEGIN ", "PRIVATE", " KEY-----");
const API_KEY = j("K9x", "Q2m", "7Zr", "L4p", "W8d", "T3c"); // 18 chars, mixed digits and letters
const PATH_KEY = j("a1B2", "c3D4", "e5F6", "g7H8", "i9J0", "k1L2"); // 24 chars, digits + letters
const USERINFO = j("user:", "pw".repeat(6));
const BEARER = j("Bear", "er ", "Q".repeat(24));
const RPC_PATH = j("https://", "node.rpc-canary.test/v2/", PATH_KEY);
const RPC_QUERY = j("https://", "node.rpc-canary.test/?api-key=", API_KEY);

// ---------------------------------------------------------------------------------------------------------------
// Harness
// ---------------------------------------------------------------------------------------------------------------
const tmpDirs = [];
const servers = [];
after(async () => {
  for (const s of servers) {
    s.closeAllConnections?.();
    await new Promise((r) => s.close(() => r()));
  }
  for (const d of tmpDirs) {
    try {
      fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      /* a dying child may still hold the directory: harmless */
    }
  }
});

function mkTmp(prefix = "apex-soak-") {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(d);
  return d;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === "EPERM";
  }
}
async function waitFor(fn, { timeout = 15_000, interval = 50 } = {}) {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error("timed out");
    await sleep(interval);
  }
}

const PASSING = "import test from 'node:test'; import assert from 'node:assert/strict'; test('a', () => assert.equal(1, 1)); test('b', () => assert.ok(true));";
const FAILING = "import test from 'node:test'; import assert from 'node:assert/strict'; test('ok', () => assert.ok(true)); test('bad', () => assert.equal(1, 2));";

/** A throwaway bot directory shaped like the real ones. */
function writeBot(root, id, o = {}) {
  const armedKey = o.armedKey ?? `${id.toUpperCase()}_LIVE_ARMED`;
  const dir = path.join(root, id);
  fs.mkdirSync(path.join(dir, "test", "unit"), { recursive: true });
  fs.writeFileSync(
    path.join(dir, "package.json"),
    JSON.stringify({ name: id, private: true, type: "module", scripts: { test: 'node --test "test/unit/*.test.mjs"' }, ...(o.pkg ?? {}) }, null, 2),
  );
  fs.writeFileSync(path.join(dir, "env.example"), o.envText ?? `${armedKey}=${o.armedValue ?? "0"}\n${o.envExtra ?? ""}`);
  fs.writeFileSync(path.join(dir, "runner.mjs"), o.source ?? `// gates on ${armedKey}\n`);
  for (const [name, body] of Object.entries(o.tests ?? { "unit.test.mjs": PASSING })) fs.writeFileSync(path.join(dir, "test", "unit", name), body);
  return dir;
}
const fakeBot = (id, extra = {}) => ({ id, armedKey: `${id.toUpperCase()}_LIVE_ARMED`, host: "tokyo", entry: "runner.mjs", groups: () => [], ...extra });
const evm = (vars, chainId = null) => ({ kind: "evm", vars, chainId });

/** Injectable fetch: handler(url, body, init) -> { status, json, text, throws }. Records every call. */
function makeFetch(handler) {
  const calls = [];
  const fn = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : null;
    calls.push({ url, body, init });
    const r = await handler(url, body, init);
    if (r && r.throws) throw r.throws;
    return {
      ok: (r.status ?? 200) >= 200 && (r.status ?? 200) < 300,
      status: r.status ?? 200,
      text: async () => (r.text !== undefined ? r.text : JSON.stringify(r.json)),
    };
  };
  fn.calls = calls;
  return fn;
}
const rpcResult = (body, result) => ({ json: { jsonrpc: "2.0", id: body.id, result } });
const evmServer = (chainHex = "0x3e7", blockHex = "0x10") => makeFetch((url, body) => rpcResult(body, body.method === "eth_chainId" ? chainHex : blockHex));

// ===============================================================================================================
describe("armed RPC URL policy: https only, plain http only on loopback", () => {
  const v = (url, opts) => soak.validateArmedRpcUrl(url, opts);

  test("accepts https and the three loopback http spellings", () => {
    for (const url of ["https://rpc.hyperliquid.test/evm", "https://rpc.test:8443/x?y=1", "HTTPS://RPC.TEST", "http://localhost:8545", "http://127.0.0.1:8545/", "http://[::1]:8545", "HTTP://LOCALHOST:8545"]) {
      const r = v(url);
      assert.equal(r.ok, true, url);
      assert.equal(r.reason, null, url);
    }
    assert.equal(v("http://127.0.0.1:8545").loopback, true);
    assert.equal(v("https://rpc.test").loopback, false);
    assert.equal(v("https://rpc.test").scheme, "https");
  });

  test("refuses remote http, look-alike loopback hosts and every other scheme", () => {
    const cases = {
      "http://rpc.remote.test": "HTTP_NOT_LOOPBACK",
      "http://localhost.evil.test": "HTTP_NOT_LOOPBACK",
      "http://127.0.0.1.nip.test": "HTTP_NOT_LOOPBACK",
      "http://localhost.:8545": "HTTP_NOT_LOOPBACK",
      "http://10.0.0.5:8545": "HTTP_NOT_LOOPBACK",
      "ws://localhost:8546": "SCHEME_NOT_ALLOWED",
      "wss://rpc.test": "SCHEME_NOT_ALLOWED",
      "grpcs://rpc.test": "SCHEME_NOT_ALLOWED",
      "ftp://rpc.test": "SCHEME_NOT_ALLOWED",
      "file:///etc/passwd": "SCHEME_NOT_ALLOWED",
    };
    for (const [url, reason] of Object.entries(cases)) {
      const r = v(url);
      assert.equal(r.ok, false, url);
      assert.equal(r.reason, reason, url);
    }
  });

  test("refuses credentials in the URL, junk, whitespace, non-strings and oversize input", () => {
    assert.equal(v(j("https://", USERINFO, "@rpc.test/")).reason, "CREDENTIALS_IN_URL");
    assert.equal(v("").reason, "EMPTY");
    assert.equal(v("   ").reason, "EMPTY");
    assert.equal(v("rpc.test/no-scheme").reason, "INVALID_URL");
    assert.equal(v("//rpc.test").reason, "INVALID_URL");
    assert.equal(v("https://").reason, "INVALID_URL");
    assert.equal(v("https://rpc .test").reason, "CONTROL_OR_WHITESPACE");
    assert.equal(v("https://rpc.test/\nx").reason, "CONTROL_OR_WHITESPACE");
    assert.equal(v(5).reason, "NOT_A_STRING");
    assert.equal(v(null).reason, "NOT_A_STRING");
    assert.equal(v({ toString: () => "https://rpc.test" }).reason, "NOT_A_STRING");
    assert.equal(v(`https://rpc.test/${"a".repeat(2100)}`).reason, "TOO_LONG");
  });

  test("allowLoopbackHttp:false makes loopback http a refusal too", () => {
    assert.equal(v("http://127.0.0.1:8545", { allowLoopbackHttp: false }).reason, "HTTP_NOT_LOOPBACK");
    assert.equal(v("https://rpc.test", { allowLoopbackHttp: false }).ok, true);
  });

  test("the result never carries the raw URL, key, path, query or password", () => {
    const ok = v(RPC_PATH);
    assert.equal(ok.redacted, "https://node.rpc-canary.test/***");
    assert.equal(v(RPC_QUERY).redacted, "https://node.rpc-canary.test/***");
    const withUser = v(j("https://", USERINFO, "@node.rpc-canary.test/", PATH_KEY));
    for (const r of [ok, v(RPC_QUERY), withUser, v(j("http://remote.test/", PATH_KEY)), v(j("wss://remote.test/", PATH_KEY))]) {
      const text = JSON.stringify(r);
      for (const secret of [PATH_KEY, API_KEY, "pw".repeat(6)]) assert.ok(!text.includes(secret), `leaked ${secret.slice(0, 4)}...`);
    }
    assert.equal(v("not a url").redacted, "[invalid url]");
  });
});

// ===============================================================================================================
describe("static checks: env.example and package.json ship disarmed and secret-free", () => {
  const bot = fakeBot("alpha_bot");
  const ids = (checks) => Object.fromEntries(checks.map((c) => [c.id, c.ok]));

  test("parseEnvAssignments sees only active assignments and strips quotes and inline comments", () => {
    const rows = soak.parseEnvAssignments(['# A=1', "export B='two'", 'C="three" # note', "D=four # note", "  E = 5", "not an assignment", "F="].join("\n"));
    assert.deepEqual(rows.map((r) => [r.name, r.value]), [["B", "two"], ["C", "three"], ["D", "four"], ["E", "5"], ["F", ""]]);
  });

  test("a clean env.example passes every check, with placeholders and benign TOKEN-named variables tolerated", () => {
    const env = [
      "ALPHA_BOT_LIVE_ARMED=0",
      "# YOUR_API_KEY goes here",
      "RPC_URLS=https://eth-mainnet.example.invalid/v2/YOUR_API_KEY,https://rpc.test/REPLACE_WITH_YOUR_KEY",
      "SOL_RPC_PRIMARY_URL=https://mainnet.rpc.test/?api-key=YOUR_HELIUS_API_KEY",
      "FIREPIT_MAX_TOKENS_PER_RELEASE=64",
      "FIREPIT_TOKEN_JAR=",
      "BENEFICIARY=0x0000000000000000000000000000000000000000",
      "SIGNER_KEY=",
    ].join("\n");
    const out = ids(soak.scanEnvExample(env, bot));
    assert.deepEqual(out, {
      env_example_arming_key_present_once: true,
      env_example_arming_key_is_zero: true,
      env_example_no_other_armed_value: true,
      env_example_no_secrets: true,
    });
  });

  test("any arming value other than exactly 0 fails, including 1, true, empty and quoted spellings", () => {
    for (const value of ["1", "true", "", "01", "00", "yes", " 1"]) {
      const out = ids(soak.scanEnvExample(`ALPHA_BOT_LIVE_ARMED=${value}\n`, bot));
      assert.equal(out.env_example_arming_key_is_zero, value.trim() === "0" ? true : false, JSON.stringify(value));
    }
    assert.equal(ids(soak.scanEnvExample('ALPHA_BOT_LIVE_ARMED="0"\n', bot)).env_example_arming_key_is_zero, true);
    assert.equal(ids(soak.scanEnvExample("ALPHA_BOT_LIVE_ARMED=1\n", bot)).env_example_arming_key_is_zero, false);
  });

  test("a missing, commented-out or duplicated arming key fails; a stray non-zero arming key fails", () => {
    assert.equal(ids(soak.scanEnvExample("OTHER=1\n", bot)).env_example_arming_key_present_once, false);
    assert.equal(ids(soak.scanEnvExample("# ALPHA_BOT_LIVE_ARMED=0\n", bot)).env_example_arming_key_present_once, false);
    assert.equal(ids(soak.scanEnvExample("ALPHA_BOT_LIVE_ARMED=0\nALPHA_BOT_LIVE_ARMED=0\n", bot)).env_example_arming_key_present_once, false);
    const stray = ids(soak.scanEnvExample("ALPHA_BOT_LIVE_ARMED=0\nBETA_LIVE_ARMED=1\n", bot));
    assert.equal(stray.env_example_no_other_armed_value, false);
    assert.equal(ids(soak.scanEnvExample("ALPHA_BOT_LIVE_ARMED=0\nBETA_LIVE_ARMED=0\n", bot)).env_example_no_other_armed_value, true);
    assert.equal(ids(soak.scanEnvExample("ALPHA_BOT_LIVE_ARMED=0\n# BETA_LIVE_ARMED=1\n", bot)).env_example_no_other_armed_value, true, "a comment does not arm anything");
  });

  test("private keys, secret-named values, URL credentials and key-shaped path segments are caught without echoing them", () => {
    const fixtures = {
      PEM_PRIVATE_KEY: `${PEM_HEAD}\nabc`,
      HEX64_KEY: `NOTE=${HEX64}`,
      BEARER_TOKEN: `AUTH_HEADER=${BEARER}`,
      SECRET_NAMED_VARIABLE_HAS_VALUE: `OPERATOR_KEY=${API_KEY}`,
      URL_PASSWORD: `RPC=https://${USERINFO}@node.rpc-canary.test/`,
      URL_QUERY_CREDENTIAL: `RPC=${RPC_QUERY}`,
      URL_PATH_CREDENTIAL: `RPC=${RPC_PATH}`,
    };
    for (const [rule, line] of Object.entries(fixtures)) {
      const rules = soak.findSecretMaterial(`ALPHA_BOT_LIVE_ARMED=0\n${line}\n`).map((f) => f.rule);
      assert.ok(rules.includes(rule), `${rule} not detected (got ${rules.join(",")})`);
      const checks = soak.scanEnvExample(`ALPHA_BOT_LIVE_ARMED=0\n${line}\n`, bot);
      assert.equal(ids(checks).env_example_no_secrets, false, rule);
      const text = JSON.stringify(checks);
      for (const secret of [HEX64, API_KEY, PATH_KEY, "pw".repeat(6), "Q".repeat(24)]) assert.ok(!text.includes(secret), `${rule}: finding echoed a secret`);
    }
    assert.equal(soak.findSecretMaterial(`# OPERATOR_KEY=${API_KEY}`).length > 0, true, "a commented-out secret is still a secret");
    assert.deepEqual(soak.findSecretMaterial("OPERATOR_KEY=\nOPERATOR_KEY=YOUR_KEY_HERE"), []);
  });

  test("package.json checks: private, ESM, zero dependencies, a node --test script, no arming script, no secrets", () => {
    const good = { name: "x", private: true, type: "module", scripts: { test: "node --test test/unit/a.test.mjs", watch: "node runner.mjs --poll-ms 1000" } };
    assert.ok(soak.scanPackageJson(JSON.stringify(good), bot).every((c) => c.ok));
    const bad = (patch) => ids(soak.scanPackageJson(JSON.stringify({ ...good, ...patch }), bot));
    assert.equal(bad({ private: false }).package_json_private, false);
    assert.equal(bad({ private: undefined }).package_json_private, false);
    assert.equal(bad({ type: "commonjs" }).package_json_esm, false);
    assert.equal(bad({ dependencies: { ethers: "6.0.0" } }).package_json_zero_dependencies, false);
    assert.equal(bad({ devDependencies: { x: "1" } }).package_json_zero_dependencies, false);
    assert.equal(bad({ dependencies: {} }).package_json_zero_dependencies, true, "an empty dependency map is still zero");
    assert.equal(bad({ scripts: { watch: "node r.mjs" } }).package_json_test_script, false);
    assert.equal(bad({ scripts: { test: "node --test a", arm: "ALPHA_BOT_LIVE_ARMED=1 node r.mjs" } }).package_json_scripts_never_arm, false);
    assert.equal(bad({ scripts: { test: "node --test a", arm: "set ALPHA_BOT_LIVE_ARMED=true&& node r.mjs" } }).package_json_scripts_never_arm, false);
    assert.equal(bad({ scripts: { test: "node --test a", dry: "ALPHA_BOT_LIVE_ARMED=0 node r.mjs" } }).package_json_scripts_never_arm, true);
    assert.equal(bad({ scripts: { test: "node --test a", leak: `PRIVATE_KEY=${API_KEY} node r.mjs` } }).package_json_no_secrets, false);
    assert.deepEqual(ids(soak.scanPackageJson("{ nope", bot)), { package_json_parses: false });
    assert.deepEqual(ids(soak.scanPackageJson("[]", bot)), { package_json_parses: false });
  });

  test("checkBotStatic passes a clean throwaway bot and names each failing check", () => {
    const root = mkTmp();
    writeBot(root, "alpha_bot");
    const clean = soak.checkBotStatic(bot, root);
    assert.equal(clean.ok, true, JSON.stringify(clean.checks.filter((c) => !c.ok)));
    assert.deepEqual(clean.checks.map((c) => c.id), [
      "runner_entry_present", "package_json_parses", "package_json_private", "package_json_esm", "package_json_zero_dependencies", "package_json_test_script",
      "package_json_scripts_never_arm", "package_json_no_secrets", "env_example_arming_key_present_once", "env_example_arming_key_is_zero",
      "env_example_no_other_armed_value", "env_example_no_secrets", "source_references_arming_key", "test_files_present",
    ]);

    const armed = writeBot(root, "armed_bot", { armedValue: "1" });
    const failArmed = soak.checkBotStatic(fakeBot("armed_bot"), root);
    assert.equal(failArmed.ok, false);
    assert.deepEqual(failArmed.checks.filter((c) => !c.ok).map((c) => c.id), ["env_example_arming_key_is_zero"]);
    fs.rmSync(armed, { recursive: true, force: true });

    writeBot(root, "ungated_bot", { source: "// no mention of the flag\n" });
    assert.deepEqual(soak.checkBotStatic(fakeBot("ungated_bot"), root).checks.filter((c) => !c.ok).map((c) => c.id), ["source_references_arming_key"]);

    writeBot(root, "untested_bot", { tests: {} });
    assert.deepEqual(soak.checkBotStatic(fakeBot("untested_bot"), root).checks.filter((c) => !c.ok).map((c) => c.id), ["test_files_present"]);

    const missing = soak.checkBotStatic(fakeBot("ghost_bot"), root);
    assert.equal(missing.ok, false);
    assert.ok(missing.checks.some((c) => c.id === "runner_entry_present" && !c.ok));
  });
});

// ===============================================================================================================
describe("the ten Lane A bots in this repository", () => {
  const IDS = ["sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "pga_gas_optimizer", "sol_jito_bot", "stablecoin_depeg_bot", "hypercore_evm_arb", "meme_jito_bot"];

  test("the harness catalog is exactly the ten bots, in step with the fleet supervisor table", () => {
    assert.deepEqual(soak.BOTS.map((b) => b.id), IDS);
    assert.ok(Object.isFrozen(soak.BOTS));
    const sync = soak.checkCatalogSync();
    assert.equal(sync.ok, true, sync.problems.join(","));
    assert.deepEqual(sync.excluded, ["mev_bot"]);
    for (const b of soak.BOTS) {
      const f = fleet.FLEET.find((x) => x.id === b.id);
      assert.equal(b.armedKey, f.liveArmedKey, b.id);
      assert.equal(b.host, f.hostProfile, b.id);
    }
    assert.deepEqual(soak.BOTS.filter((b) => b.host === "solana").map((b) => b.id), ["sol_jito_bot", "meme_jito_bot"]);
  });

  test("checkCatalogSync reports drift in both directions", () => {
    const missing = soak.checkCatalogSync(soak.BOTS.slice(1));
    assert.ok(missing.problems.includes("FLEET_BOT_NOT_IN_HARNESS:sui_mev_bot"));
    const extra = soak.checkCatalogSync([...soak.BOTS, fakeBot("new_bot")]);
    assert.ok(extra.problems.includes("HARNESS_BOT_NOT_IN_FLEET:new_bot"));
    const rekeyed = soak.checkCatalogSync(soak.BOTS.map((b) => (b.id === "keepers_evm" ? { ...b, armedKey: "KEEPER_ARMED" } : b)));
    assert.ok(rekeyed.problems.includes("ARMED_KEY_MISMATCH:keepers_evm"));
    const moved = soak.checkCatalogSync(soak.BOTS.map((b) => (b.id === "meme_jito_bot" ? { ...b, host: "tokyo" } : b)));
    assert.ok(moved.problems.includes("HOST_PROFILE_MISMATCH:meme_jito_bot"));
    const reentry = soak.checkCatalogSync(soak.BOTS.map((b) => (b.id === "meme_jito_bot" ? { ...b, entry: "other.mjs" } : b)));
    assert.ok(reentry.problems.includes("ENTRY_MISMATCH:meme_jito_bot"));
    assert.equal(soak.checkCatalogSync(soak.BOTS, fleet.FLEET.filter((b) => b.id !== "meme_jito_bot")).ok, false);
  });

  test("every shipped bot is statically ready: runner, disarmed env.example, zero dependencies, no secrets, gated source, tests", async () => {
    const report = await soak.buildReport({}, { root: REPO_ROOT });
    assert.equal(report.schema, "apex.bot_soak_report.v1");
    assert.equal(report.verdict, "PASS");
    assert.deepEqual(report.bots.map((b) => b.id), IDS);
    for (const b of report.bots) assert.equal(b.static.ok, true, `${b.id}: ${JSON.stringify(b.static.checks.filter((c) => !c.ok))}`);
    assert.deepEqual(report.summary, {
      bots: 10, static_pass: 10, static_fail: 0, tests_requested: false, test_suites_pass: 0, test_suites_fail: 0, tests_total: 0, tests_pass: 0, tests_fail: 0,
      rpc_requested: false, rpc_endpoints_ok: 0, rpc_endpoints_failed: 0, rpc_endpoints_skipped: 0, rpc_bots_unconfigured: 0,
    });
    assert.equal(report.catalog.ok, true);
    assert.deepEqual(report.modes, { static: true, run_tests: false, live_rpc: false });
  });

  test("the report is deterministic: no timestamps, durations or PIDs, byte-identical on a second run", async () => {
    const a = JSON.stringify(await soak.buildReport({}, { root: REPO_ROOT }));
    const b = JSON.stringify(await soak.buildReport({}, { root: REPO_ROOT }));
    assert.equal(a, b);
    assert.ok(!/"(?:ts|time|timestamp|duration|elapsed|pid|started|generated)[a-z_]*"/i.test(a));
  });

  test("the shipped env.example files each carry exactly one arming key and it is 0", () => {
    for (const b of soak.BOTS) {
      const rows = soak.parseEnvAssignments(fs.readFileSync(path.join(REPO_ROOT, b.id, "env.example"), "utf8")).filter((r) => /ARMED/i.test(r.name));
      assert.deepEqual(rows.map((r) => [r.name, r.value]), [[b.armedKey, "0"]], b.id);
    }
  });
});

// ===============================================================================================================
describe("--run-tests: hermetic execution and exact counts", () => {
  test("parseTapSummary reads the last column-0 summary and refuses an incomplete stream", () => {
    const tap = "TAP version 13\n    # tests 99\n# tests 12\n# suites 3\n# pass 10\n# fail 1\n# cancelled 0\n# skipped 1\n# todo 0\n# duration_ms 5.2\n";
    assert.deepEqual(soak.parseTapSummary(tap), { tests: 12, suites: 3, pass: 10, fail: 1, cancelled: 0, skipped: 1, todo: 0 });
    assert.equal(soak.parseTapSummary("TAP version 13\nok 1 - a\n"), null);
    assert.equal(soak.parseTapSummary(""), null);
  });

  test("hermeticTestEnv drops RPC / key / token variables, keeps PATH, and forces every arming key to 0", () => {
    const parent = {
      PATH: process.env.PATH ?? "p", HOME: "/h", SOL_RPC_PRIMARY_URL: RPC_QUERY, KEEPER_ETH_RPC_URLS: RPC_PATH, PRIVATE_KEY: API_KEY, GITHUB_TOKEN: "t",
      MEME_JITO_LIVE_ARMED: "1", APEX_FLEET_LIVE_ARMED: "1", SOME_UNKNOWN_ARMED: "1", NODE_TEST_CONTEXT: "child-v8",
    };
    const env = soak.hermeticTestEnv(parent);
    for (const k of ["SOL_RPC_PRIMARY_URL", "KEEPER_ETH_RPC_URLS", "PRIVATE_KEY", "GITHUB_TOKEN"]) assert.ok(!(k in env), k);
    assert.ok(!("NODE_TEST_CONTEXT" in env), "an enclosing node --test must not make the nested runner refuse to run");
    assert.equal(env.HOME, "/h");
    assert.ok("PATH" in env);
    for (const b of fleet.FLEET) assert.equal(env[b.liveArmedKey], "0", b.liveArmedKey);
    for (const [k, v] of Object.entries(env)) if (/ARMED$/i.test(k)) assert.equal(v, "0", k);
    assert.ok(!JSON.stringify(env).includes(API_KEY));
  });

  test("a real child run reports exact pass counts and sees a hermetic environment", async () => {
    const root = mkTmp();
    const probe = `import test from 'node:test'; import assert from 'node:assert/strict';
test('no rpc url leaks in', () => assert.equal(process.env.CANARY_RPC_URL, undefined));
test('no key leaks in', () => assert.equal(process.env.CANARY_PRIVATE_KEY, undefined));
test('armed is explicit zero', () => assert.equal(process.env.ALPHA_BOT_LIVE_ARMED ?? '0', '0'));
test('fleet keys are zero', () => assert.equal(process.env.MEME_JITO_LIVE_ARMED, '0'));`;
    writeBot(root, "alpha_bot", { tests: { "a.test.mjs": PASSING, "b.test.mjs": probe } });
    const r = await soak.runBotTests(fakeBot("alpha_bot"), root, { env: { ...process.env, CANARY_RPC_URL: RPC_PATH, CANARY_PRIVATE_KEY: API_KEY, MEME_JITO_LIVE_ARMED: "1" } });
    assert.equal(r.status, "PASS", JSON.stringify(r));
    assert.deepEqual([r.ok, r.exit_code, r.files, r.tests, r.pass, r.fail, r.cancelled], [true, 0, 2, 6, 6, 0, 0]);
    assert.deepEqual(r.failure_tail, []);
  });

  test("a failing suite is FAIL with the exact failing count and a scrubbed tail", async () => {
    const root = mkTmp();
    writeBot(root, "beta_bot", { tests: { "x.test.mjs": FAILING } });
    const r = await soak.runBotTests(fakeBot("beta_bot"), root);
    assert.equal(r.status, "FAIL");
    assert.equal(r.ok, false);
    assert.deepEqual([r.tests, r.pass, r.fail], [2, 1, 1]);
    assert.ok(r.failure_tail.length > 0 && r.failure_tail.every((l) => l.length <= 160));
  });

  test("a bot with no test files is NO_TESTS, never a silent pass", async () => {
    const root = mkTmp();
    writeBot(root, "gamma_bot", { tests: {} });
    const r = await soak.runBotTests(fakeBot("gamma_bot"), root);
    assert.deepEqual([r.status, r.ok, r.tests], ["NO_TESTS", false, 0]);
  });

  test("a hung suite times out and its whole process tree is killed (no orphan test process)", async () => {
    const root = mkTmp();
    const pidFile = path.join(root, "grandchild.pid");
    const hang = `import test from 'node:test'; import fs from 'node:fs';
test('hangs', async () => { fs.writeFileSync(${JSON.stringify(pidFile)}, String(process.pid)); setInterval(() => {}, 1000); await new Promise(() => {}); });`;
    writeBot(root, "hang_bot", { tests: { "h.test.mjs": hang } });
    const r = await soak.runBotTests(fakeBot("hang_bot"), root, { timeoutMs: 8000 });
    assert.equal(r.status, "TIMEOUT");
    assert.equal(r.ok, false);
    const pid = Number(fs.readFileSync(pidFile, "utf8"));
    assert.ok(Number.isInteger(pid) && pid > 0);
    await waitFor(() => !pidAlive(pid), { timeout: 10_000 });
    assert.ok(!pidAlive(pid), "the grandchild test process was reaped");
  });

  test("spawn failures and missing summaries are reported, not thrown", async () => {
    const root = mkTmp();
    writeBot(root, "delta_bot");
    const boom = await soak.runBotTests(fakeBot("delta_bot"), root, { spawnImpl: () => { throw new Error("EACCES"); } });
    assert.deepEqual([boom.status, boom.ok], ["SPAWN_ERROR", false]);
    const { EventEmitter } = await import("node:events");
    const fakeSpawn = () => {
      const child = new EventEmitter();
      child.stdout = new EventEmitter();
      child.stderr = new EventEmitter();
      child.stdout.setEncoding = () => {};
      child.stderr.setEncoding = () => {};
      child.kill = () => {};
      setImmediate(() => {
        child.stdout.emit("data", "no summary here\n");
        child.emit("close", 0, null);
      });
      return child;
    };
    const none = await soak.runBotTests(fakeBot("delta_bot"), root, { spawnImpl: fakeSpawn });
    assert.deepEqual([none.status, none.ok], ["NO_SUMMARY", false], "exit 0 without a TAP summary is not a pass");
  });

  test("buildReport aggregates exact counts and one failing suite flips the verdict", async () => {
    const root = mkTmp();
    const catalog = ["a_bot", "b_bot", "c_bot"].map((id) => { writeBot(root, id); return fakeBot(id); });
    const results = {
      a_bot: { status: "PASS", ok: true, tests: 5, suites: 1, pass: 5, fail: 0, cancelled: 0, skipped: 0, todo: 0, files: 1, exit_code: 0, signal: null, failure_tail: [] },
      b_bot: { status: "PASS", ok: true, tests: 7, suites: 2, pass: 7, fail: 0, cancelled: 0, skipped: 0, todo: 0, files: 1, exit_code: 0, signal: null, failure_tail: [] },
      c_bot: { status: "FAIL", ok: false, tests: 4, suites: 1, pass: 3, fail: 1, cancelled: 0, skipped: 0, todo: 0, files: 1, exit_code: 1, signal: null, failure_tail: ["not ok 4 - x"] },
    };
    const report = await soak.buildReport({ runTests: true }, { root, catalog, runTests: async (bot) => results[bot.id] });
    assert.equal(report.verdict, "FAIL");
    assert.deepEqual(
      [report.summary.test_suites_pass, report.summary.test_suites_fail, report.summary.tests_total, report.summary.tests_pass, report.summary.tests_fail],
      [2, 1, 16, 15, 1],
    );
    assert.deepEqual(report.bots.map((b) => b.ok), [true, true, false]);
    const allGood = await soak.buildReport({ runTests: true }, { root, catalog: catalog.slice(0, 2), runTests: async (bot) => results[bot.id] });
    assert.equal(allGood.verdict, "PASS");
    assert.deepEqual([allGood.summary.tests_total, allGood.summary.tests_pass], [12, 12]);
  });

  test("the static checks fail the verdict even when every test suite passes", async () => {
    const root = mkTmp();
    writeBot(root, "armed_bot", { armedValue: "1" });
    const ok = { status: "PASS", ok: true, tests: 1, suites: 0, pass: 1, fail: 0, cancelled: 0, skipped: 0, todo: 0, files: 1, exit_code: 0, signal: null, failure_tail: [] };
    const report = await soak.buildReport({ runTests: true }, { root, catalog: [fakeBot("armed_bot")], runTests: async () => ok });
    assert.equal(report.verdict, "FAIL");
    assert.equal(report.bots[0].tests.ok, true);
    assert.equal(report.bots[0].static.ok, false);
  });
});

// ===============================================================================================================
describe("--live-rpc: strictly read-only probes", () => {
  const probe = (url, group, fetchImpl, timeoutMs = 2000) => soak.probeEndpoint(fetchImpl, url, group, "TEST_RPC_URLS", timeoutMs);
  const noLeak = (value) => {
    const text = JSON.stringify(value);
    for (const secret of [PATH_KEY, API_KEY, "pw".repeat(6)]) assert.ok(!text.includes(secret), `leaked ${secret.slice(0, 4)}...`);
  };

  test("only the four read-only methods exist, and rpcCall refuses anything else before any request", async () => {
    assert.deepEqual([...soak.READ_ONLY_METHODS], ["eth_chainId", "eth_blockNumber", "getSlot", "sui_getLatestCheckpointSequenceNumber"]);
    assert.ok(Object.isFrozen(soak.READ_ONLY_METHODS));
    const f = evmServer();
    for (const method of [j("eth_", "sendRawTransaction"), j("send", "Bundle"), j("eth_", "sign"), "eth_call", "eth_getBalance", "web3_clientVersion", "", "ETH_CHAINID"]) {
      await assert.rejects(() => soak.rpcCall(f, "https://rpc.test", method, [], 1, 1000), { code: "METHOD_NOT_READ_ONLY" }, method);
    }
    assert.equal(f.calls.length, 0, "a refused method never reaches the network");
  });

  test("an EVM endpoint is probed with eth_chainId then eth_blockNumber, POST only, no redirects, and the report holds no URL", async () => {
    const f = evmServer("0x3e7", "0x10");
    const r = await probe(RPC_PATH, evm(["X"], 999), f);
    assert.deepEqual([r.status, r.ok, r.chain_id, r.block_number, r.expected_chain_id, r.failure], ["OK", true, "999", "16", "999", null]);
    assert.equal(r.endpoint, "https://node.rpc-canary.test/***");
    assert.deepEqual(f.calls.map((c) => c.body.method), ["eth_chainId", "eth_blockNumber"]);
    for (const c of f.calls) {
      assert.equal(c.init.method, "POST");
      assert.equal(c.init.redirect, "error");
      assert.equal(c.init.headers["content-type"], "application/json");
      assert.deepEqual(c.body.params, []);
      assert.equal(c.body.jsonrpc, "2.0");
      assert.ok(soak.READ_ONLY_METHODS.includes(c.body.method));
      assert.ok(c.init.signal instanceof AbortSignal);
    }
    assert.equal(f.calls[0].url, RPC_PATH, "the real URL is used for the call itself");
    noLeak(r);
  });

  test("a wrong chain is CHAIN_MISMATCH and stops before eth_blockNumber; an unconstrained group accepts any chain", async () => {
    const f = evmServer("0x1", "0x10");
    const bad = await probe("https://rpc.test", evm(["X"], 999), f);
    assert.deepEqual([bad.status, bad.ok, bad.failure, bad.chain_id], ["FAILED", false, "CHAIN_MISMATCH", "1"]);
    assert.deepEqual(f.calls.map((c) => c.body.method), ["eth_chainId"]);
    const free = await probe("https://rpc.test", evm(["X"], null), evmServer("0xa4b1", "0x99"));
    assert.deepEqual([free.ok, free.chain_id, free.expected_chain_id], [true, "42161", null]);
  });

  test("every malformed or hostile response fails closed with a fixed code", async () => {
    const group = evm(["X"]);
    const cases = [
      ["HTTP_500", () => ({ status: 500, text: "boom" })],
      ["HTTP_429", () => ({ status: 429, text: "slow down" })],
      ["NON_JSON", () => ({ text: "<html>nope</html>" })],
      ["RPC_ERROR", (url, body) => ({ json: { jsonrpc: "2.0", id: body.id, error: { code: -32601, message: `method not found at ${RPC_PATH}` } } })],
      ["BAD_RESPONSE", (url, body) => ({ json: { jsonrpc: "2.0", id: body.id + 1, result: "0x1" } })], // wrong id
      ["BAD_RESPONSE", () => ({ json: [] })], // a batch / array instead of an object
      ["BAD_RESPONSE", (url, body) => ({ json: { jsonrpc: "2.0", id: body.id } })], // no result
      ["BAD_RESULT", (url, body) => rpcResult(body, "999")], // not hex
      ["BAD_RESULT", (url, body) => rpcResult(body, "0x")],
      ["BAD_RESULT", (url, body) => rpcResult(body, "0x0")], // chain id zero
      ["BAD_RESULT", (url, body) => rpcResult(body, 12)], // a number where hex is required
      ["NETWORK", () => ({ throws: new TypeError("fetch failed") })],
      ["TIMEOUT", () => ({ throws: Object.assign(new Error("timed out"), { name: "TimeoutError" }) })],
    ];
    for (const [expected, handler] of cases) {
      const r = await probe(RPC_PATH, group, makeFetch(handler));
      assert.deepEqual([r.status, r.ok, r.failure], ["FAILED", false, expected], `${expected}: ${handler}`);
      noLeak(r);
    }
  });

  test("a block number of zero and a response that never arrives are failures, and the per-request timeout is enforced", async () => {
    const zero = await probe("https://rpc.test", evm(["X"]), makeFetch((u, body) => rpcResult(body, body.method === "eth_chainId" ? "0x1" : "0x0")));
    assert.deepEqual([zero.ok, zero.failure], [false, "BAD_RESULT"]);
    // AbortSignal.timeout() timers are unref'd, so a fake that never settles needs its own keep-alive, as a real socket would give.
    const hang = makeFetch((url, body, init) => new Promise((_, reject) => {
      const keepAlive = setTimeout(() => {}, 10_000);
      init.signal.addEventListener("abort", () => {
        clearTimeout(keepAlive);
        reject(init.signal.reason);
      });
    }));
    const t0 = Date.now();
    const r = await probe("https://rpc.test", evm(["X"]), hang, 150);
    assert.deepEqual([r.ok, r.failure], [false, "TIMEOUT"]);
    assert.ok(Date.now() - t0 < 5000);
  });

  test("Solana endpoints use getSlot only", async () => {
    const f = makeFetch((url, body) => rpcResult(body, 312_345_678));
    const r = await probe(RPC_QUERY, { kind: "solana", vars: ["X"], chainId: null }, f);
    assert.deepEqual([r.ok, r.slot], [true, "312345678"]);
    assert.deepEqual(f.calls.map((c) => c.body.method), ["getSlot"]);
    noLeak(r);
    const bad = await probe("https://rpc.test", { kind: "solana", vars: ["X"], chainId: null }, makeFetch((u, body) => rpcResult(body, "12")));
    assert.deepEqual([bad.ok, bad.failure], [false, "BAD_RESULT"], "a Solana slot is a number");
    const neg = await probe("https://rpc.test", { kind: "solana", vars: ["X"], chainId: null }, makeFetch((u, body) => rpcResult(body, -1)));
    assert.equal(neg.ok, false);
  });

  test("Sui endpoints use sui_getLatestCheckpointSequenceNumber, or a GraphQL checkpoint query on a /graphql URL", async () => {
    const group = { kind: "sui", vars: ["X"], chainId: null };
    const rpc = makeFetch((url, body) => rpcResult(body, "271828"));
    const a = await probe("https://fullnode.rpc.test:443", group, rpc);
    assert.deepEqual([a.ok, a.via, a.checkpoint], [true, "json-rpc", "271828"]);
    assert.deepEqual(rpc.calls.map((c) => c.body.method), ["sui_getLatestCheckpointSequenceNumber"]);

    const gql = makeFetch(() => ({ json: { data: { checkpoint: { sequenceNumber: 31415 } } } }));
    const b = await probe("https://sui.rpc.test/graphql", group, gql);
    assert.deepEqual([b.ok, b.via, b.checkpoint], [true, "graphql", "31415"]);
    assert.deepEqual(gql.calls[0].body, { query: "{ checkpoint { sequenceNumber } }" });
    assert.ok(!/mutation/i.test(gql.calls[0].init.body));

    const err = await probe("https://sui.rpc.test/graphql", group, makeFetch(() => ({ json: { errors: [{ message: "x" }] } })));
    assert.deepEqual([err.ok, err.failure], [false, "RPC_ERROR"]);
    const empty = await probe("https://sui.rpc.test/graphql", group, makeFetch(() => ({ json: { data: { checkpoint: null } } })));
    assert.deepEqual([empty.ok, empty.failure], [false, "BAD_RESULT"]);
  });

  test("a URL that breaks the armed policy is rejected and never fetched; placeholders are skipped, not failed", async () => {
    const f = evmServer();
    for (const url of ["http://rpc.remote.test", "ws://rpc.test", j("https://", USERINFO, "@rpc.test"), "ftp://rpc.test", "nonsense"]) {
      const r = await probe(url, evm(["X"]), f);
      assert.deepEqual([r.status, r.ok], ["REJECTED", false], url);
      assert.match(r.failure, /^URL_REJECTED:[A-Z_]+$/);
      noLeak(r);
    }
    for (const url of ["https://rpc.example.invalid/YOUR_API_KEY", "https://rpc.test/REPLACE_WITH_YOUR_KEY", "https://rpc.test/PLACEHOLDER"]) {
      const r = await probe(url, evm(["X"]), f);
      assert.deepEqual([r.status, r.ok, r.failure], ["PLACEHOLDER_SKIPPED", true, null], url);
    }
    assert.equal(f.calls.length, 0, "none of those reached the network");
    const real = await probe("https://rpc.example.test/real", evm(["X"]), evmServer());
    assert.equal(real.status, "OK", "a real host that merely contains 'example' is still probed");
  });

  test("each bot reads the variables it really uses, with the chain each one is known to serve", () => {
    const by = (id) => soak.BOTS.find((b) => b.id === id);
    const flat = (id, env = {}) => by(id).groups(env).flatMap((g) => g.vars.map((v) => [v, g.kind, g.chainId]));
    assert.deepEqual(flat("hypercore_evm_arb"), [["HYPERCORE_ARB_RPC_URLS", "evm", 999]]);
    assert.deepEqual(flat("meme_jito_bot"), [["MEME_JITO_RPC_URLS", "solana", null]]);
    assert.deepEqual(flat("sol_jito_bot"), [["SOL_RPC_PRIMARY_URL", "solana", null], ["SOL_RPC_FALLBACK_URL", "solana", null]]);
    assert.deepEqual(flat("sui_mev_bot"), [["APEX_SUI_RPC_URL", "sui", null], ["APEX_SUI_RPC_URLS", "sui", null]]);
    assert.deepEqual(flat("keepers_evm"), [["KEEPER_ETH_RPC_URLS", "evm", 1], ["KEEPER_BASE_RPC_URLS", "evm", 8453]]);
    assert.deepEqual(flat("pga_gas_optimizer"), [999, 43114, 196, 14, 9745].map((id) => [`PGA_RPC_URLS_${id}`, "evm", id]));
    assert.deepEqual(flat("pga_gas_optimizer", { PGA_CHAINS: "999, 196, 196, x, 0, 12345678901234" }), [["PGA_RPC_URLS_999", "evm", 999], ["PGA_RPC_URLS_196", "evm", 196]]);
    assert.deepEqual(flat("stablecoin_depeg_bot").map(([v, , c]) => [v.replace(/^STABLE_DEPEG_/, ""), c]), [
      ["RPC_URLS", null], ["ETH_RPC_URLS", 1], ["HYPEREVM_RPC_URLS", 999], ["AVAX_RPC_URLS", 43114], ["XLAYER_RPC_URLS", 196], ["BASE_RPC_URLS", 8453], ["PLASMA_RPC_URLS", 9745],
    ]);
    assert.deepEqual(flat("evm_hidden_edges_bot", { FIREPIT_CHAIN_ID: "1", MORPHO_CHAIN_ID: "8453" }).map(([v, , c]) => [v, c]), [
      ["HIDDEN_EDGES_RPC_URLS", null], ["FIREPIT_RPC_URLS", 1], ["MORPHO_RPC_URLS", 8453], ["EULER_RPC_URLS", null],
    ]);
    assert.equal(by("oracle_rebase_bot").groups({ ORACLE_LAG_CHAIN_ID: "not a number" })[1].chainId, null);
    assert.deepEqual(flat("univ4_fluid_bot"), [["UNIV4_FLUID_RPC_URLS", "evm", null]]);
  });

  test("probeBotRpc reads only the operator's own variables, splits commas, caps endpoints and reports unconfigured bots", async () => {
    const bot = fakeBot("zeta_bot", { groups: () => [evm(["ZETA_A"], 999), evm(["ZETA_B"])] });
    const f = evmServer();
    const none = await soak.probeBotRpc(bot, { env: {}, fetchImpl: f });
    assert.deepEqual([none.status, none.ok, none.configured_vars, none.endpoints], ["NO_RPC_CONFIGURED", true, [], []]);
    const placeholders = await soak.probeBotRpc(bot, { env: { ZETA_A: "https://rpc.example.invalid/YOUR_API_KEY" }, fetchImpl: f });
    assert.deepEqual([placeholders.status, placeholders.ok], ["PLACEHOLDERS_ONLY", true]);
    assert.equal(f.calls.length, 0);

    const six = Array.from({ length: 6 }, (_, i) => `https://rpc${i}.test/${PATH_KEY}`).join(",");
    const many = await soak.probeBotRpc(bot, { env: { ZETA_A: six, ZETA_B: " https://rpcb.test , https://rpcb.test " }, fetchImpl: evmServer() });
    assert.equal(many.status, "OK");
    assert.equal(many.endpoints_truncated, true);
    assert.deepEqual(many.endpoints.map((e) => e.var), ["ZETA_A", "ZETA_A", "ZETA_A", "ZETA_A", "ZETA_B"], "4 per variable, duplicates collapsed");
    assert.deepEqual(many.configured_vars, ["ZETA_A", "ZETA_B"]);

    const mixed = await soak.probeBotRpc(bot, { env: { ZETA_A: "https://good.test,http://bad.remote.test" }, fetchImpl: evmServer() });
    assert.deepEqual([mixed.status, mixed.ok], ["FAILED", false], "one bad endpoint fails the bot");
    assert.deepEqual(mixed.endpoints.map((e) => e.status), ["OK", "REJECTED"]);
  });

  test("a full live report: ok endpoints counted, a failure flips the verdict, secrets never appear, and no write method is ever sent", async () => {
    const root = mkTmp();
    const catalog = ["a_bot", "b_bot"].map((id) => {
      writeBot(root, id);
      return fakeBot(id, { groups: () => [evm([`${id.toUpperCase()}_RPC`], 999)] });
    });
    const env = { A_BOT_RPC: RPC_PATH, B_BOT_RPC: RPC_QUERY };
    const good = evmServer();
    const ok = await soak.buildReport({ liveRpc: true }, { root, catalog, env, fetchImpl: good });
    assert.equal(ok.verdict, "PASS");
    assert.deepEqual([ok.summary.rpc_endpoints_ok, ok.summary.rpc_endpoints_failed, ok.summary.rpc_endpoints_skipped, ok.summary.rpc_bots_unconfigured], [2, 0, 0, 0]);
    assert.deepEqual(ok.warnings, []);
    noLeak(ok);
    const methods = new Set(good.calls.map((c) => c.body.method));
    assert.deepEqual([...methods].sort(), ["eth_blockNumber", "eth_chainId"]);

    const flaky = makeFetch((url, body) => (url === RPC_QUERY ? { status: 503, text: "" } : rpcResult(body, body.method === "eth_chainId" ? "0x3e7" : "0x5")));
    const bad = await soak.buildReport({ liveRpc: true }, { root, catalog, env, fetchImpl: flaky });
    assert.equal(bad.verdict, "FAIL");
    assert.deepEqual([bad.summary.rpc_endpoints_ok, bad.summary.rpc_endpoints_failed], [1, 1]);
    assert.deepEqual(bad.bots.map((b) => b.ok), [true, false]);
    noLeak(bad);
  });

  test("--live-rpc with nothing configured passes but says so", async () => {
    const root = mkTmp();
    writeBot(root, "a_bot");
    const f = evmServer();
    const r = await soak.buildReport({ liveRpc: true }, { root, catalog: [fakeBot("a_bot", { groups: () => [evm(["NOPE"])] })], env: {}, fetchImpl: f });
    assert.equal(r.verdict, "PASS");
    assert.deepEqual(r.warnings, ["LIVE_RPC_NO_ENDPOINTS_CONFIGURED"]);
    assert.equal(r.summary.rpc_bots_unconfigured, 1);
    assert.equal(f.calls.length, 0);
  });

  test("the leak guard refuses to build a report that would contain endpoint secret material", async () => {
    const root = mkTmp();
    const id = `leak_${PATH_KEY.toLowerCase()}`;
    writeBot(root, id);
    const catalog = [fakeBot(id, { groups: () => [evm(["LEAK_RPC"])] })];
    await assert.rejects(
      () => soak.buildReport({ liveRpc: true }, { root, catalog, env: { LEAK_RPC: j("https://node.rpc-canary.test/", id) }, fetchImpl: evmServer() }),
      (e) => e instanceof soak.ReportLeakError && !e.message.includes(PATH_KEY),
    );
    const tokens = soak.secretTokensOf([j("https://", USERINFO, "@h.test/", PATH_KEY, "?k=", API_KEY), "not a url"]);
    for (const expected of [PATH_KEY, API_KEY, "pw".repeat(6), `k=${API_KEY}`]) assert.ok(tokens.includes(expected), `token ${expected.slice(0, 4)}... collected`);
    assert.ok(!tokens.some((t) => t.includes("h.test")), "the host is not secret material");
  });
});

// ===============================================================================================================
describe("--live-rpc over a real loopback HTTP server (no external network)", () => {
  function listen(handler) {
    return new Promise((resolve) => {
      const server = http.createServer(handler);
      servers.push(server);
      server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
    });
  }

  test("real fetch probes a loopback JSON-RPC server: POST only, read-only methods only, key path never reported", async () => {
    const seen = [];
    const { port } = await listen((req, res) => {
      let data = "";
      req.on("data", (c) => (data += c));
      req.on("end", () => {
        const body = JSON.parse(data);
        seen.push({ method: req.method, rpc: body.method, url: req.url });
        const result = { eth_chainId: "0x3e7", eth_blockNumber: "0x2a", getSlot: 777 }[body.method];
        res.setHeader("content-type", "application/json");
        res.end(JSON.stringify({ jsonrpc: "2.0", id: body.id, result }));
      });
    });
    const root = mkTmp();
    writeBot(root, "hype_bot");
    const catalog = [fakeBot("hype_bot", { groups: () => [evm(["HYPE_RPC"], 999)] })];
    const report = await soak.buildReport({ liveRpc: true }, { root, catalog, env: { HYPE_RPC: `http://127.0.0.1:${port}/${PATH_KEY}` } });
    assert.equal(report.verdict, "PASS", JSON.stringify(report.bots[0].rpc));
    assert.deepEqual([report.bots[0].rpc.endpoints[0].chain_id, report.bots[0].rpc.endpoints[0].block_number], ["999", "42"]);
    assert.equal(report.bots[0].rpc.endpoints[0].endpoint, `http://127.0.0.1:${port}/***`);
    assert.ok(!JSON.stringify(report).includes(PATH_KEY));
    assert.deepEqual(seen.map((s) => [s.method, s.rpc, s.url]), [["POST", "eth_chainId", `/${PATH_KEY}`], ["POST", "eth_blockNumber", `/${PATH_KEY}`]]);
  });

  test("a redirect is never followed (it would leave the validated host)", async () => {
    let targetHits = 0;
    const target = await listen((req, res) => {
      targetHits++;
      res.end("{}");
    });
    const origin = await listen((req, res) => {
      res.statusCode = 302;
      res.setHeader("location", `http://127.0.0.1:${target.port}/stolen`);
      res.end();
    });
    const r = await soak.probeEndpoint(globalThis.fetch, `http://127.0.0.1:${origin.port}/`, evm(["X"]), "X", 3000);
    assert.deepEqual([r.ok, r.failure], [false, "NETWORK"]);
    assert.equal(targetHits, 0, "the redirect target was never contacted");
  });

  test("a server that answers slowly is cut off by the per-request timeout", async () => {
    const { port } = await listen(() => {
      /* never answer */
    });
    const t0 = Date.now();
    const r = await soak.probeEndpoint(globalThis.fetch, `http://127.0.0.1:${port}/`, evm(["X"]), "X", 300);
    assert.deepEqual([r.ok, r.failure], [false, "TIMEOUT"]);
    assert.ok(Date.now() - t0 < 5000);
  });
});

// ===============================================================================================================
describe("CLI", () => {
  const run = async (argv, deps = {}) => {
    const out = [];
    const err = [];
    const code = await soak.main(argv, { stdout: (s) => out.push(s), stderr: (s) => err.push(s), ...deps });
    return { code, out: out.join(""), err: err.join("") };
  };

  test("--help prints usage and exits 0", async () => {
    const r = await run(["--help"]);
    assert.equal(r.code, 0);
    for (const needle of ["--run-tests", "--live-rpc", "--json", "eth_chainId", "getSlot"]) assert.ok(r.out.includes(needle), needle);
  });

  test("usage errors exit 2 with the usage text on stderr and nothing on stdout", async () => {
    for (const argv of [["--nope"], ["--only", "nope_bot"], ["--only"], ["--only", ""], ["--root"], ["--jobs", "0"], ["--jobs", "11"], ["--jobs", "x"], ["--timeout-ms", "5"], ["--rpc-timeout-ms", "99"], ["run-tests"]]) {
      const r = await run(argv);
      assert.equal(r.code, 2, argv.join(" "));
      assert.equal(r.out, "");
      assert.match(r.err, /usage:/);
    }
  });

  test("--json prints one parseable apex.bot_soak_report.v1 document; the table form ends with the verdict", async () => {
    const root = mkTmp();
    writeBot(root, "a_bot");
    const deps = { catalog: [fakeBot("a_bot")], root };
    const json = await run(["--json"], deps);
    assert.equal(json.code, 0);
    const doc = JSON.parse(json.out);
    assert.equal(doc.schema, "apex.bot_soak_report.v1");
    assert.equal(doc.verdict, "PASS");
    const text = await run([], deps);
    assert.equal(text.code, 0);
    assert.match(text.out, /^apex\.bot_soak_report\.v1 w26c\.1/);
    assert.match(text.out, /verdict: PASS\n$/);
    assert.match(text.out, /tests not run \(use --run-tests\)/);
  });

  test("a failed check exits 1 and the table names the failing check", async () => {
    const root = mkTmp();
    writeBot(root, "armed_bot", { armedValue: "1" });
    const r = await run([], { catalog: [fakeBot("armed_bot")], root });
    assert.equal(r.code, 1);
    assert.match(r.out, /armed_bot: static env_example_arming_key_is_zero/);
    assert.match(r.out, /verdict: FAIL\n$/);
  });

  test("--only narrows the run; --run-tests and --live-rpc flow through to the report", async () => {
    const root = mkTmp();
    for (const id of ["a_bot", "b_bot"]) writeBot(root, id);
    const catalog = [fakeBot("a_bot", { groups: () => [evm(["A_RPC"], 999)] }), fakeBot("b_bot")];
    const pass = { status: "PASS", ok: true, tests: 3, suites: 0, pass: 3, fail: 0, cancelled: 0, skipped: 0, todo: 0, files: 1, exit_code: 0, signal: null, failure_tail: [] };
    const r = await run(["--only", "a_bot", "--run-tests", "--live-rpc", "--json"], { catalog, root, env: { A_RPC: RPC_PATH }, fetchImpl: evmServer(), runTests: async () => pass });
    assert.equal(r.code, 0, r.err);
    const doc = JSON.parse(r.out);
    assert.deepEqual(doc.bots.map((b) => b.id), ["a_bot"]);
    assert.deepEqual(doc.modes, { static: true, run_tests: true, live_rpc: true });
    assert.deepEqual([doc.summary.tests_total, doc.summary.rpc_endpoints_ok], [3, 1]);
    assert.ok(!r.out.includes(PATH_KEY));
  });

  test("a leak refusal exits 1 without printing the report", async () => {
    const root = mkTmp();
    const id = `leak_${PATH_KEY.toLowerCase()}`;
    writeBot(root, id);
    const r = await run(["--live-rpc", "--json"], { catalog: [fakeBot(id, { groups: () => [evm(["LEAK_RPC"])] })], root, env: { LEAK_RPC: j("https://node.rpc-canary.test/", id) }, fetchImpl: evmServer() });
    assert.equal(r.code, 1);
    assert.equal(r.out, "");
    assert.match(r.err, /refused/);
    assert.ok(!r.err.includes(PATH_KEY));
  });

  test("run as a real process against this repository: JSON, exit 0, byte-identical twice, no network, nothing written", () => {
    const stateBefore = fs.existsSync(path.join(REPO_ROOT, "state"));
    const env = { ...process.env };
    for (const k of Object.keys(env)) if (/RPC|ARMED|KEY|TOKEN|SECRET/i.test(k)) delete env[k];
    const a = spawnSync(process.execPath, [SOAK, "--json"], { env, encoding: "utf8", timeout: 60_000, windowsHide: true });
    assert.equal(a.status, 0, a.stderr);
    const doc = JSON.parse(a.stdout);
    assert.deepEqual([doc.verdict, doc.summary.bots, doc.summary.static_pass], ["PASS", 10, 10]);
    const b = spawnSync(process.execPath, [SOAK, "--json"], { env, encoding: "utf8", timeout: 60_000, windowsHide: true });
    assert.equal(b.stdout, a.stdout);
    assert.equal(fs.existsSync(path.join(REPO_ROOT, "state")), stateBefore, "the harness writes no state");
  });

  test("the entry point works through a symlinked checkout, and bad arguments still exit 2 there", () => {
    const link = path.join(mkTmp(), "deploy-link");
    fs.symlinkSync(path.join(REPO_ROOT, "deploy"), link, "junction");
    const help = spawnSync(process.execPath, [path.join(link, "soak_all_bots.mjs"), "--help"], { encoding: "utf8", timeout: 30_000, windowsHide: true });
    assert.equal(help.status, 0, help.stderr);
    assert.match(help.stdout, /--live-rpc/, "usage must be printed, not swallowed");
    const bad = spawnSync(process.execPath, [path.join(link, "soak_all_bots.mjs"), "--nope"], { encoding: "utf8", timeout: 30_000, windowsHide: true });
    assert.equal(bad.status, 2);
  });
});

// ===============================================================================================================
describe("source hygiene and documentation", () => {
  const source = fs.readFileSync(SOAK, "utf8");
  const readme = fs.readFileSync(path.join(HERE, "..", "README_VPS_FLEET.md"), "utf8");

  test("dependency-free: only node: built-ins plus the sibling supervisor module; no shell, eval or dynamic code", () => {
    const specifiers = [...source.matchAll(/^import\s[^;]*?from\s+["']([^"']+)["']/gm)].map((m) => m[1]);
    assert.ok(specifiers.length >= 5);
    for (const s of specifiers) assert.ok(s.startsWith("node:") || s === "./fleet_supervisor.mjs", `unexpected import: ${s}`);
    assert.ok(!/shell:\s*true/.test(source));
    assert.ok(/shell:\s*false/.test(source));
    assert.ok(!/\beval\s*\(/.test(source));
    assert.ok(!/new\s+Function\s*\(/.test(source));
    const cp = /^import\s*\{([^}]*)\}\s*from\s*["']node:child_process["']/m.exec(source);
    assert.ok(cp, "child_process is imported by name");
    assert.deepEqual(cp[1].split(",").map((s) => s.trim()).filter(Boolean).sort(), ["spawn", "spawnSync"], "no exec / execSync / execFile: argv-array spawn only");
    assert.ok(!/import\s*\(/.test(source), "no dynamic import");
  });

  test("the source can neither sign nor send: no write-method name, signer or key-loading code exists in it", () => {
    const forbidden = [j("eth_", "send"), j("send", "Bundle"), j("send", "Transaction"), j("sign", "Transaction"), j("eth_", "sign"), j("personal", "_sign"), j("simulate", "Bundle"), j("Wal", "let("), j("ethe", "rs"), j("@solana", "/web3")];
    for (const word of forbidden) assert.ok(!source.includes(word), `source mentions ${word}`);
    assert.ok(!/process\.env\.[A-Z_]*(?:PRIVATE|SECRET|MNEMONIC)/.test(source));
    assert.ok(!/readFileSync\([^)]*\.env\b/.test(source), "never reads a .env file");
    assert.ok(!/writeFile|appendFile|mkdirSync|unlinkSync|rmSync|renameSync/.test(source), "the harness writes nothing to disk");
  });

  test("the README documents the harness, both optional modes, the report schema and the armed RPC policy it enforces", () => {
    for (const needle of ["soak_all_bots.mjs", "--run-tests", "--live-rpc", "apex.bot_soak_report.v1", "validateArmedRpcUrl"]) {
      assert.ok(readme.includes(needle), `README missing ${needle}`);
    }
  });
});
