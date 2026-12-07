/**
 * W69 PR #779 round 2 (cross-vendor review, REQUEST_CHANGES): deploy/fleet_supervisor.mjs Solana feed sidecars.
 *   F1 key-shaped values bypassed buildReadOnlySidecarEnv (hex / suiprivkey under the x-token, whitespace-padded base58 /
 *      keypair, mixed-case mnemonic, a key appended to an own provider URL or embedded in JSON);
 *   F2 the open /^SOL_RELAY_/ allowlist let key-file path variables reach the relay;
 *   F3 assertSolanaFeedWiring missed: both buses unset, port vs socket of one string, _PORT and _SOCKET on one side, port 0 /
 *      non-numeric, SOL_JITO_PRODUCER=0 with the writer;
 *   F4 sidecar onceArgs [] ran the live loop until ONCE_TIMEOUT under --once.
 * Every fake key below is built at run time (no secret-shaped literal in the source: security_audit hardcoded_secrets).
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import * as relayMod from "../../deploy/solana_laserstream_relay.mjs";
import { assertWriterEnvReadOnly } from "../../sol_jito_bot/live_pool_snapshot_writer.mjs";
import { base58Encode } from "../../sol_jito_bot/sol_live_tx_signer.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const tmpDirs = [];
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
});
const mkTmp = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-r2-"));
  tmpDirs.push(d);
  return d;
};

function baseEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) if (!/ARMED/i.test(k) && !k.startsWith("APEX_FLEET_") && !k.startsWith("SOL_") && !k.startsWith("MEME_")) env[k] = v;
  return { ...env, ...extra };
}

// ---- fake key material and legitimate values, built at run time ----------------------------------------------------
const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const b58Shape = (len) => Array.from(crypto.randomBytes(len), (b) => B58_ALPHABET[b % 58]).join("");
const HEX64 = crypto.randomBytes(32).toString("hex");
const HEX128 = crypto.randomBytes(64).toString("hex");
const SUI_PRIV = ["suiprivkey1", "q".repeat(4), crypto.randomBytes(24).toString("hex").replace(/[^a-z0-9]/g, "")].join("");
const BASE58_KEY = base58Encode(crypto.randomBytes(64));
const KEYPAIR_ARRAY = `[${Array.from({ length: 64 }, (_, i) => (i * 7) % 256).join(",")}]`;
const PEM = ["-----BEGIN", "PRIVATE KEY-----"].join(" ") + "\nMC4CAQAwBQYDK2VwBCIEI\n" + ["-----END", "PRIVATE KEY-----"].join(" ");
const WORDS = ["abandon", "ability", "able", "about", "above", "absent", "absorb", "abstract", "absurd", "abuse", "access", "accident"];
const MIXED_MNEMONIC = WORDS.map((w, i) => (i % 3 === 0 ? w.toUpperCase() : i % 3 === 1 ? w[0].toUpperCase() + w.slice(1) : w)).join(" ");
const FAKE_UUID = ["0f1e2d3c", "4b5a", "6978", "8796", "a5b4c3d2e1f0"].join("-");
const PROVIDER_URL = `https://mainnet.helius-rpc.com/?api-key=${FAKE_UUID}`;
// real mainnet program ids / a mint (32-44 base58): never key-shaped
const PROGRAMS = ["whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc", "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK", "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"].join(",");
const ACCOUNTS = ["So11111111111111111111111111111111111111112", "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn"].join(",");

const pushCfg = () => fleet.resolveConfig({ profile: "eu-solana-push" });
const relaySpec = () => pushCfg().bots.find((b) => b.id === "sol_laserstream_relay");
const writerSpec = () => pushCfg().bots.find((b) => b.id === "sol_snapshot_writer");
// W69 r3: the filter is an exact match against the keys the HOST configures, no longer a shape guess. Every key below is
// configured for a bot on this host, so each encoding of it must be refused; the same shapes that are NOT a configured key
// are a token / an id and pass ((a') below).
const HOST_KEYS = { APEX_SUI_PRIVATE_KEY: HEX64, ORACLE_REBASE_PRIVATE_KEY: HEX128, APEX_SOL_PRIVATE_KEY: BASE58_KEY, MEME_JITO_PRIVATE_KEY: KEYPAIR_ARRAY };
const relayEnv = (extra, keys = HOST_KEYS) => fleet.buildChildEnv(baseEnv({ ...keys, ...extra }), relaySpec(), { fleetLiveArmed: true });
const writerEnv = (extra, keys = HOST_KEYS) => fleet.buildChildEnv(baseEnv({ ...keys, ...extra }), writerSpec(), { fleetLiveArmed: true });

describe("W69 r2 F1 (r3 contract): a configured host key never reaches a read-only sidecar", () => {
  it("(a) a configured hex64 / hex128 key, and any suiprivkey, under the relay's x-token are dropped", () => {
    for (const val of [HEX64, `0x${HEX64}`, HEX128, SUI_PRIV]) {
      assert.equal(relayEnv({ SOL_RELAY_X_TOKEN: val }).SOL_RELAY_X_TOKEN, undefined, `x-token ${val.slice(0, 12)}...`);
    }
  });

  it("(a') r3: the same hex / base58 / array shapes that are NO configured key pass (a 64-hex x-token is a token)", () => {
    for (const val of [HEX64, HEX128, BASE58_KEY, KEYPAIR_ARRAY]) assert.equal(relayEnv({ SOL_RELAY_X_TOKEN: val }, {}).SOL_RELAY_X_TOKEN, val);
  });

  it("(b) a whitespace-padded configured base58 key / keypair array under the x-token is dropped", () => {
    for (const val of [` ${BASE58_KEY}`, `${BASE58_KEY}\n`, `\t${KEYPAIR_ARRAY} `, `${KEYPAIR_ARRAY}\n`]) {
      assert.equal(relayEnv({ SOL_RELAY_X_TOKEN: val }).SOL_RELAY_X_TOKEN, undefined);
    }
  });

  it("(c) a mixed-case mnemonic under ANY allowlisted variable reaches neither sidecar", () => {
    const r = relayEnv({ SOL_RELAY_PROGRAMS: MIXED_MNEMONIC, SOL_RELAY_COMMITMENT: MIXED_MNEMONIC, SOL_RELAY_X_TOKEN: MIXED_MNEMONIC });
    assert.equal(r.SOL_RELAY_PROGRAMS, undefined);
    assert.equal(r.SOL_RELAY_COMMITMENT, undefined);
    assert.equal(r.SOL_RELAY_X_TOKEN, undefined);
    const w = writerEnv({ SOL_JITO_SNAPSHOT_CONFIG: MIXED_MNEMONIC, SOL_JITO_POOL_SNAPSHOT_FILE: `  ${MIXED_MNEMONIC}  ` });
    assert.equal(w.SOL_JITO_SNAPSHOT_CONFIG, undefined);
    assert.equal(w.SOL_JITO_POOL_SNAPSHOT_FILE, undefined);
    assert.equal(fleet.isSecretEnvValue(MIXED_MNEMONIC), true, "isSecretEnvValue sees any case too");
  });

  it("(d) a configured key (or a PEM / mnemonic / suiprivkey) appended to an own provider URL or embedded in JSON is dropped", () => {
    const leaks = [
      `${PROVIDER_URL}&k=${BASE58_KEY}`,
      `${PROVIDER_URL}#${HEX64}`,
      `${PROVIDER_URL}\n${PEM}`,
      `${PROVIDER_URL},${KEYPAIR_ARRAY}`,
      `${PROVIDER_URL}&seed=${encodeURIComponent(MIXED_MNEMONIC)}`,
      `https://eu.laserstream.example.invalid/${SUI_PRIV}`,
    ];
    for (const val of leaks) {
      assert.equal(relayEnv({ SOL_RELAY_ENDPOINT: val }).SOL_RELAY_ENDPOINT, undefined, `endpoint ${val.slice(-24)}`);
      assert.equal(relayEnv({ SOL_RELAY_X_TOKEN: val }).SOL_RELAY_X_TOKEN, undefined);
      assert.equal(writerEnv({ SOL_JITO_SNAPSHOT_RPC_URLS: val }).SOL_JITO_SNAPSHOT_RPC_URLS, undefined, `rpc list ${val.slice(-24)}`);
    }
    for (const json of [JSON.stringify({ key: HEX64 }), JSON.stringify({ kp: JSON.parse(KEYPAIR_ARRAY) }), JSON.stringify({ k: BASE58_KEY })]) {
      assert.equal(relayEnv({ SOL_RELAY_ACCOUNTS: json }).SOL_RELAY_ACCOUNTS, undefined);
      assert.equal(writerEnv({ SOL_JITO_SNAPSHOT_CONFIG: json }).SOL_JITO_SNAPSHOT_CONFIG, undefined);
    }
  });

  it("the x-token is a secret NAME only, not an own credentialed URL (ownEnvPatterns)", () => {
    const relay = fleet.SOLANA_FEED_SIDECARS.find((s) => s.id === "sol_laserstream_relay");
    assert.ok(!relay.ownEnvPatterns.some((re) => re.test("SOL_RELAY_X_TOKEN")));
    assert.ok(relay.ownEnvPatterns.some((re) => re.test("SOL_RELAY_ENDPOINT")));
  });

  it("legitimate values still pass: api-key RPC URLs, an x-token (UUID / opaque), program ids and pubkeys", () => {
    const tritonToken = ["t", crypto.randomBytes(16).toString("hex")].join("");
    for (const xToken of [FAKE_UUID, tritonToken, "relay-x-token-0123456789"]) {
      const r = relayEnv({ SOL_RELAY_ENDPOINT: PROVIDER_URL, SOL_RELAY_X_TOKEN: xToken, SOL_RELAY_PROGRAMS: PROGRAMS, SOL_RELAY_ACCOUNTS: ACCOUNTS, SOL_RELAY_LOGS_MENTIONS: PROGRAMS, SOL_RELAY_COMMITMENT: "processed", SOL_RELAY_STREAM: "live-grpc", SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_RELAY_MEME_FEED: "state/paper/meme_jito_bot/feed.jsonl" });
      assert.equal(r.SOL_RELAY_ENDPOINT, PROVIDER_URL);
      assert.equal(r.SOL_RELAY_X_TOKEN, xToken);
      assert.equal(r.SOL_RELAY_PROGRAMS, PROGRAMS);
      assert.equal(r.SOL_RELAY_ACCOUNTS, ACCOUNTS);
      assert.equal(r.SOL_RELAY_STREAM, "live-grpc");
      assert.equal(r.SOL_RELAY_EVENT_BUS_PORT, "7311");
    }
    const rpcs = [PROVIDER_URL, "https://eu-sol.example.invalid/?api-key=0123456789abcdef0123", `https://solana-mainnet.g.alchemy.com/v2/${crypto.randomBytes(16).toString("hex")}`].join(",");
    const w = writerEnv({ SOL_JITO_SNAPSHOT_RPC_URLS: rpcs, SOL_JITO_SNAPSHOT_CONFIG: "sol_jito_bot/live_snapshot_config.example.json", SOL_JITO_POOL_SNAPSHOT_FILE: "state/paper/sol_snapshot_writer/live_pool_snapshot.json" });
    assert.equal(w.SOL_JITO_SNAPSHOT_RPC_URLS, rpcs);
    assert.equal(w.SOL_JITO_SNAPSHOT_CONFIG, "sol_jito_bot/live_snapshot_config.example.json");
    for (const v of [PROVIDER_URL, FAKE_UUID, PROGRAMS, ACCOUNTS, b58Shape(44), b58Shape(32), crypto.randomBytes(31).toString("hex"), crypto.randomBytes(48).toString("hex"), "a b c"]) {
      assert.equal(fleet.containsPrivateKeyMaterial(v), false, `legit: ${v.slice(0, 20)}`);
    }
  });
});

describe("W69 r2 F2: the relay's env is a closed list; key-file paths never reach it", () => {
  const KEYFILE_VARS = ["SOL_RELAY_KEYFILE", "SOL_RELAY_KEYPATH", "SOL_RELAY_SIGNER_FILE", "SOL_RELAY_WALLET_FILE", "SOL_RELAY_ID_JSON", "SOL_RELAY_KEY_PATH", "SOL_RELAY_WALLET_PATH"];

  it("key-file path variables and unknown SOL_RELAY_* names are dropped; the read names pass", () => {
    const extra = Object.fromEntries(KEYFILE_VARS.map((k) => [k, "/root/.config/solana/id.json"]));
    const env = relayEnv({ ...extra, SOL_RELAY_UNKNOWN: "x", SOL_RELAY_MODE: "live-grpc", SOL_RELAY_STREAM: "live-grpc" });
    for (const k of [...KEYFILE_VARS, "SOL_RELAY_UNKNOWN", "SOL_RELAY_MODE"]) assert.equal(env[k], undefined, k);
    assert.equal(env.SOL_RELAY_STREAM, "live-grpc");
    assert.deepEqual(Object.keys(env).filter((k) => k.startsWith("SOL_RELAY_")).sort(), ["SOL_RELAY_STREAM"]);
  });

  it("the closed list is exactly what the relay reads (its settings + endpoint / x-token by name)", () => {
    assert.deepEqual([...fleet.SOL_RELAY_ENV_NAMES].sort(), [
      "SOL_RELAY_ACCOUNTS", "SOL_RELAY_COMMITMENT", "SOL_RELAY_ENDPOINT", "SOL_RELAY_EVENT_BUS_PORT", "SOL_RELAY_EVENT_BUS_SOCKET",
      "SOL_RELAY_LOGS_MENTIONS", "SOL_RELAY_MEME_FEED", "SOL_RELAY_PROGRAMS", "SOL_RELAY_STREAM", "SOL_RELAY_X_TOKEN",
    ]);
    assert.ok(fleet.SOL_RELAY_ENV_NAMES.includes(relayMod.DEFAULT_ENDPOINT_ENV));
    assert.ok(fleet.SOL_RELAY_ENV_NAMES.includes(relayMod.DEFAULT_X_TOKEN_ENV));
    if (typeof relayMod.relayArgvFromEnv === "function") {
      // stacked Lane A supervised mode (#780): every variable it maps must be admitted (APEX_FLEET_STATE_DIR is ours)
      const probe = Object.fromEntries(fleet.SOL_RELAY_ENV_NAMES.map((k) => [k, "v"]));
      const all = relayMod.relayArgvFromEnv({ ...probe, APEX_FLEET_STATE_DIR: "s" });
      const mapped = relayMod.relayArgvFromEnv(probe);
      assert.equal(all.length, mapped.length + 2);
    }
  });

  it("key-file names are secret-named for every bot, and the writer refuses them in its own env", () => {
    for (const k of KEYFILE_VARS.filter((n) => n !== "SOL_RELAY_ID_JSON")) {
      assert.equal(fleet.isSecretEnvName(k), true, k);
      assert.throws(() => assertWriterEnvReadOnly({ [k]: "/root/.config/solana/id.json" }), /never receives a signing key/, k);
    }
    assert.doesNotThrow(() => assertWriterEnvReadOnly({ SOL_JITO_POOL_SNAPSHOT_FILE: "s.json", SOL_JITO_SNAPSHOT_CONFIG: "c.json" }));
  });
});

describe("W69 r2 F3: assertSolanaFeedWiring parses each bus side into a typed descriptor", () => {
  // r3: every fixture also names what a push host now requires (relay endpoint + subscription, writer RPC list)
  const required = { SOL_RELAY_ENDPOINT: PROVIDER_URL, SOL_RELAY_PROGRAMS: PROGRAMS, SOL_JITO_SNAPSHOT_RPC_URLS: PROVIDER_URL };
  const ok = { ...required, SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_JITO_EVENT_BUS_PORT: "7311", SOL_JITO_SNAPSHOT_CONFIG: "c.json", SOL_JITO_POOL_SNAPSHOT_FILE: "s.json" };
  const noBus = { ...required, SOL_JITO_SNAPSHOT_CONFIG: "c.json", SOL_JITO_POOL_SNAPSHOT_FILE: "s.json" };

  it("both buses unset on a relay + sol_jito_bot host is refused (it used to pass as null === null)", () => {
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), noBus), /is unset: the bot would silently poll/);
  });

  it("a port on one side and a socket on the other, with the same string, is refused", () => {
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...noBus, SOL_RELAY_EVENT_BUS_PORT: "7311", SOL_JITO_EVENT_BUS_SOCKET: "7311" }), /same kind and value/);
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...noBus, SOL_RELAY_EVENT_BUS_SOCKET: "7311", SOL_JITO_EVENT_BUS_PORT: "7311" }), /same kind and value/);
  });

  it("_PORT and _SOCKET both set on one side is refused (the relay / bot would crash-loop into QUARANTINED)", () => {
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_RELAY_EVENT_BUS_SOCKET: "/run/apex/bus.sock" }), /SOL_RELAY_EVENT_BUS_PORT and SOL_RELAY_EVENT_BUS_SOCKET are both set/);
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_JITO_EVENT_BUS_SOCKET: "/run/apex/bus.sock" }), /SOL_JITO_EVENT_BUS_PORT and SOL_JITO_EVENT_BUS_SOCKET are both set/);
  });

  it("port 0, out of range or non-numeric is refused, on either side", () => {
    for (const bad of ["0", "65536", "99999", "-1", "73a1", "7311.5", "0x1c8f"]) {
      assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_RELAY_EVENT_BUS_PORT: bad, SOL_JITO_EVENT_BUS_PORT: bad }), /integer port in 1\.\.65535/, bad);
      assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_JITO_EVENT_BUS_PORT: bad }), /integer port in 1\.\.65535/, bad);
    }
  });

  it("SOL_JITO_PRODUCER=0 with the writer and sol_jito_bot both enabled is refused", () => {
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_JITO_PRODUCER: "0" }), /SOL_JITO_PRODUCER=0/);
    assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), { ...ok, SOL_JITO_PRODUCER: "1" }));
  });

  it("equal descriptors pass: the same port (leading zero), or the same socket path resolved against the root", () => {
    const cfg = pushCfg();
    assert.deepEqual(fleet.assertSolanaFeedWiring(cfg, { ...ok, SOL_JITO_EVENT_BUS_PORT: "07311" }).botBus, { kind: "port", port: 7311 });
    const w = fleet.assertSolanaFeedWiring(cfg, { ...noBus, SOL_RELAY_EVENT_BUS_SOCKET: "state/bus.sock", SOL_JITO_EVENT_BUS_SOCKET: path.join(cfg.root, "state", "bus.sock") });
    assert.equal(w.relayBus.kind, "socket");
    assert.equal(w.relayBus.path, path.resolve(cfg.root, "state/bus.sock"));
    assert.throws(() => fleet.assertSolanaFeedWiring(cfg, { ...noBus, SOL_RELAY_EVENT_BUS_SOCKET: "state/a.sock", SOL_JITO_EVENT_BUS_SOCKET: "state/b.sock" }), /same kind and value/);
  });

  it("hosts without the sidecars are untouched; a relay without sol_jito_bot needs no bus", () => {
    assert.equal(fleet.assertSolanaFeedWiring(fleet.resolveConfig({ profile: "eu-solana-meme" }), { SOL_JITO_EVENT_BUS_PORT: "0" }).relay, false);
    const relayOnly = fleet.resolveConfig({ only: ["sol_laserstream_relay", "meme_jito_bot"] });
    assert.equal(fleet.assertSolanaFeedWiring(relayOnly, { SOL_RELAY_ENDPOINT: PROVIDER_URL }).relayBus, null);
  });
  // (fleet.main --run reaching assertSolanaFeedWiring before any spawn is covered in w69_solana_feed_sidecars.test.mjs; a
  // main() call here would START a real supervisor on unfixed code instead of failing.)
});

describe("W69 r2 F4: --once runs each sidecar bounded, never until ONCE_TIMEOUT", () => {
  it("the writer's once argv is --once; the relay's is a bounded --duration-sec 1", () => {
    const cfg = pushCfg();
    const once = (id) => cfg.bots.find((b) => b.id === id).onceArgv.slice(1);
    assert.deepEqual(once("sol_snapshot_writer"), ["--once"]);
    assert.deepEqual(once("sol_laserstream_relay"), ["--duration-sec", "1"]);
    assert.equal(relayMod.parseRelayCliArgs(["--duration-sec", "1"]).durationSec, 1, "the relay's own bounded-run flag");
  });

  const ONCE_TUNABLES = { tickMs: 20, gracefulStopMs: 1_000, onceTimeoutMs: 30_000 };
  async function runOnceTimed(only, env) {
    const cfg = fleet.resolveConfig({ root: REPO, stateRoot: mkTmp(), only, tunables: ONCE_TUNABLES });
    const events = [];
    const sup = new fleet.FleetSupervisor({ cfg, env, lock: false, echo: (line) => events.push(String(line)) });
    const t0 = Date.now();
    const result = await sup.runOnce();
    sup.killAllNow();
    return { result, ms: Date.now() - t0, events: events.join("") };
  }

  it("--once with the real writer: one fetch, then a terminal state well before ONCE_TIMEOUT", async () => {
    const out = mkTmp();
    const env = baseEnv({ SOL_JITO_SNAPSHOT_CONFIG: path.join(REPO, "sol_jito_bot", "live_snapshot_config.example.json"), SOL_JITO_POOL_SNAPSHOT_FILE: path.join(out, "snap.json"), SOL_JITO_SNAPSHOT_RPC_URLS: "http://127.0.0.1:1/" });
    const { result, ms, events } = await runOnceTimed(["sol_snapshot_writer"], env);
    assert.ok(ms < ONCE_TUNABLES.onceTimeoutMs - 5_000, `finished in ${ms} ms`);
    assert.doesNotMatch(events, /ONCE_TIMEOUT/);
    assert.equal(result.bots.sol_snapshot_writer, "FAILED", "the refused RPC is reported (exit 1), not hung");
  });

  it("--once with the real relay in supervised live mode (#780 stacked) stops after its bounded duration", async (t) => {
    if (typeof relayMod.relayArgvFromEnv !== "function") return t.skip("relay supervised mode is the stacked Lane A PR (#780)");
    const env = baseEnv({ SOL_RELAY_STREAM: "live-ws", SOL_RELAY_ENDPOINT: "ws://127.0.0.1:1/stream" });
    const { ms, events } = await runOnceTimed(["sol_laserstream_relay"], env);
    assert.ok(ms < ONCE_TUNABLES.onceTimeoutMs - 5_000, `finished in ${ms} ms`);
    assert.doesNotMatch(events, /ONCE_TIMEOUT/);
  });
});
