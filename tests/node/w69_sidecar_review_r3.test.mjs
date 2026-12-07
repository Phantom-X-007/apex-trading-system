/**
 * W69 PR #779 round 3 (cross-vendor review R2, REQUEST_CHANGES): deploy/fleet_supervisor.mjs Solana feed sidecars.
 *   R2-F1 the shape regexes dropped legitimate own values SILENTLY: a JWT x-token (0 / O / I / l inside it made a false
 *         base58-80..92 match), a 64-hex Yellowstone x-token (`openssl rand -hex 32`), a stray `%` (decodeURIComponent threw);
 *         the relay then started without its x-token (HTTP 401) and nothing noticed. A dropped SOL_RELAY_PROGRAMS left a
 *         slot-only relay whose heartbeats kept sol_jito_bot's push "healthy" (that half: sol_jito_bot unit
 *         w69_sol_push_delta_liveness.test.mjs).
 *   R2-F2 real keys still passed in encodings the shapes missed: base64 (Sui 32 / 33-byte keystore form, 64-byte Solana
 *         keypair), double URL-encoding, JSON \u escapes, zero-width characters splitting a key.
 * Round 3 drops shape guessing: a value is refused when it holds a key THIS HOST configures (exact fingerprints, any
 * encoding), a key-file path, or an unambiguous PEM / suiprivkey / mnemonic; and every own variable that is set but would not
 * reach the sidecar fails the start, naming the variable (never the value).
 * Every fake key below is generated at run time (no secret-shaped literal in the source: security_audit hardcoded_secrets).
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";
import { base58Encode } from "../../sol_jito_bot/sol_live_tx_signer.mjs";
import { encodeSuiPrivateKey, parseSuiPrivateKey } from "../../sui_mev_bot/sui_ed25519_signer.mjs";

const tmpDirs = [];
after(() => {
  for (const d of tmpDirs) fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
});
const mkTmp = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-r3-"));
  tmpDirs.push(d);
  return d;
};

function baseEnv(extra = {}) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (/ARMED|PRIVATE_?KEY|KEY_?PAIR|KEY_?FILE|MNEMONIC/i.test(k) || k.startsWith("APEX_") || k.startsWith("SOL_") || k.startsWith("MEME_")) continue;
    env[k] = v;
  }
  return { ...env, ...extra };
}

// ---- real key material, generated per run -------------------------------------------------------------------------
const ed25519Pub = (seed) =>
  Buffer.from(
    crypto
      .createPublicKey(crypto.createPrivateKey({ key: Buffer.concat([Buffer.from("302e020100300506032b657004220420", "hex"), seed]), format: "der", type: "pkcs8" }))
      .export({ format: "der", type: "spki" })
      .subarray(12),
  );
const SOL_SEED = crypto.randomBytes(32);
const SOL_PUB = ed25519Pub(SOL_SEED);
const SOL_KP = Buffer.concat([SOL_SEED, SOL_PUB]); // the 64-byte Solana keypair (seed || public key)
const SOL_WALLET = base58Encode(SOL_PUB); // the bot's own wallet address: public, a sidecar may subscribe to it
const SUI_SEED = crypto.randomBytes(32);
const SUI_KEYSTORE_ENTRY = Buffer.concat([Buffer.from([0]), SUI_SEED]).toString("base64"); // sui.keystore: base64(flag || seed)
const MEME_SEED = crypto.randomBytes(32);
const EVM_KEY = crypto.randomBytes(32);

const dir = mkTmp();
const writeKey = (name, text) => {
  const p = path.join(dir, name);
  fs.writeFileSync(p, text, { mode: 0o600 });
  return p;
};
const SOL_KEYPAIR_FILE = writeKey("sol_jito.json", JSON.stringify([...SOL_KP]));
const SUI_KEY_FILE = writeKey("sui.key", `${encodeSuiPrivateKey(SUI_SEED)}\n`);
const SUI_KEYSTORE_FILE = writeKey("sui.keystore", JSON.stringify([SUI_KEYSTORE_ENTRY]));
const EVM_KEY_FILE = writeKey("keeper.key", `0x${EVM_KEY.toString("hex")}\n`);
// a wallet file that also carries its public key: the public key must never become a fingerprint
const MEME_WALLET_FILE = writeKey("meme.json", JSON.stringify({ publicKey: base58Encode(ed25519Pub(MEME_SEED)), secretKey: base58Encode(MEME_SEED) }));

/** What an EU push host configures: every bot key the sidecars must never receive. */
const HOST_KEYS = {
  APEX_SOL_KEYPAIR_FILE: SOL_KEYPAIR_FILE,
  APEX_SUI_PRIVATE_KEY_FILE: SUI_KEY_FILE,
  APEX_SUI_KEYSTORE: SUI_KEYSTORE_FILE,
  MEME_JITO_PRIVATE_KEY_FILE: MEME_WALLET_FILE,
  KEEPER_PRIVATE_KEY_FILE: EVM_KEY_FILE,
};

// ---- legitimate provider values (fake credentials built at run time) ------------------------------------------------
const uuid = () => crypto.randomUUID();
const JWT = [
  Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url"),
  Buffer.from(JSON.stringify({ sub: "0OIl0OIl-relay", aud: "laserstream", exp: 1_900_000_000 })).toString("base64url"),
  // a signature dense in 0 / O / I / l (the base58-excluded characters that split round 2's false base58 matches)
  `${"0OIl".repeat(4)}${crypto.randomBytes(48).toString("base64url")}`,
].join(".");
const HEX64_TOKEN = crypto.randomBytes(32).toString("hex"); // openssl rand -hex 32: a real Yellowstone x-token format
const PROGRAMS = ["whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc", "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK", "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo"].join(",");
const ACCOUNTS = ["So11111111111111111111111111111111111111112", "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", SOL_WALLET].join(",");
const ENDPOINTS = [
  `https://mainnet.helius-rpc.com/?api-key=${uuid()}`,
  `https://laserstream-mainnet-fra.helius-rpc.com/?api-key=${uuid()}`,
  `https://example-name.solana-mainnet.quiknode.pro/${crypto.randomBytes(20).toString("hex")}/`,
  `https://example-name.solana-mainnet.quiknode.pro:10000/${crypto.randomBytes(20).toString("hex")}`,
  `https://example-mainnet.rpcpool.com/${uuid()}`,
  `https://solana-mainnet.g.alchemy.com/v2/${crypto.randomBytes(16).toString("base64url")}`,
  `https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles?uuid=${uuid()}`,
  `https://grpc.example.invalid:443/?x-token=${HEX64_TOKEN}`,
];

const pushCfg = () => fleet.resolveConfig({ profile: "eu-solana-push" });
const bot = (cfg, id) => cfg.bots.find((b) => b.id === id);
/** A complete, valid eu-solana-push env (plus the host's bot keys), with `extra` on top. */
const pushEnv = (extra = {}) =>
  baseEnv({
    ...HOST_KEYS,
    SOL_RELAY_ENDPOINT: ENDPOINTS[1],
    SOL_RELAY_X_TOKEN: uuid(),
    SOL_RELAY_STREAM: "live-grpc",
    SOL_RELAY_PROGRAMS: PROGRAMS,
    SOL_RELAY_ACCOUNTS: ACCOUNTS,
    SOL_RELAY_EVENT_BUS_PORT: "7311",
    SOL_JITO_EVENT_BUS_PORT: "7311",
    SOL_JITO_SNAPSHOT_CONFIG: "sol_jito_bot/live_snapshot_config.example.json",
    SOL_JITO_POOL_SNAPSHOT_FILE: "state/paper/sol_snapshot_writer/live_pool_snapshot.json",
    SOL_JITO_SNAPSHOT_RPC_URLS: ENDPOINTS[0],
    ...extra,
  });
const relayEnv = (env) => fleet.buildChildEnv(env, bot(pushCfg(), "sol_laserstream_relay"), { fleetLiveArmed: true });
const writerEnv = (env) => fleet.buildChildEnv(env, bot(pushCfg(), "sol_snapshot_writer"), { fleetLiveArmed: true });

// ---- encodings ----------------------------------------------------------------------------------------------------
const pctAll = (s) => [...s].map((c) => `%${c.charCodeAt(0).toString(16).padStart(2, "0").toUpperCase()}`).join("");
const jsonEscapeAll = (s) => [...s].map((c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`).join("");
const zeroWidthSplit = (s) => [...s].join(["​", "‌", "‍", "⁠", "﻿"][s.length % 5]);
const fullWidth = (s) => [...s].map((c) => (c >= "!" && c <= "~" ? String.fromCharCode(c.charCodeAt(0) + 0xfee0) : c)).join("");

/** Every encoding of a configured key that must be refused (R2-F2). */
function encodingsOf(bytes) {
  const b64 = bytes.toString("base64");
  const hex = bytes.toString("hex");
  return {
    base64: b64,
    base64_unpadded: b64.replace(/=+$/, ""),
    base64url: bytes.toString("base64url"),
    hex_lower: hex,
    hex_upper_0x: `0x${hex.toUpperCase()}`,
    base58: base58Encode(bytes),
    json_array_spaced: `[ ${[...bytes].join(", ")} ]`,
    url_encoded: encodeURIComponent(b64),
    double_url_encoded: encodeURIComponent(encodeURIComponent(b64)),
    every_char_double_pct: pctAll(pctAll(b64)),
    json_u_escapes: jsonEscapeAll(b64),
    zero_width_split: zeroWidthSplit(b64),
    fullwidth_nfkc: fullWidth(hex),
    in_query: `${ENDPOINTS[0]}&k=${encodeURIComponent(b64)}`,
    in_json: JSON.stringify({ header: { "x-token": b64 } }),
  };
}

describe("W69 r3 R2-F2: a key this host configures is refused in every encoding", () => {
  const cases = {
    "Sui 32-byte seed (APEX_SUI_PRIVATE_KEY_FILE, suiprivkey file)": SUI_SEED,
    "Sui 33-byte keystore form (flag || seed)": Buffer.concat([Buffer.from([0]), SUI_SEED]),
    "Solana 64-byte keypair (APEX_SOL_KEYPAIR_FILE)": SOL_KP,
    "Solana seed half of that keypair": SOL_SEED,
    "meme wallet seed (MEME_JITO_PRIVATE_KEY_FILE, JSON wallet with a publicKey field)": MEME_SEED,
    "EVM keeper key (KEEPER_PRIVATE_KEY_FILE)": EVM_KEY,
  };
  for (const [label, bytes] of Object.entries(cases)) {
    it(label, () => {
      for (const [enc, val] of Object.entries(encodingsOf(bytes))) {
        assert.equal(relayEnv(pushEnv({ SOL_RELAY_X_TOKEN: val })).SOL_RELAY_X_TOKEN, undefined, `x-token, ${enc}`);
        assert.equal(writerEnv(pushEnv({ SOL_JITO_SNAPSHOT_RPC_URLS: `${ENDPOINTS[2]}?k=${val}` })).SOL_JITO_SNAPSHOT_RPC_URLS, undefined, `rpc list, ${enc}`);
      }
    });
  }

  it("the Sui forms parseSuiPrivateKey accepts (suiprivkey, 32-byte hex, 32 / 33-byte base64) are each refused", () => {
    const forms = [encodeSuiPrivateKey(SUI_SEED), SUI_SEED.toString("hex"), SUI_SEED.toString("base64"), SUI_KEYSTORE_ENTRY, JSON.stringify([SUI_KEYSTORE_ENTRY])];
    for (const f of forms) {
      if (!f.startsWith("[")) assert.ok(parseSuiPrivateKey(f).seed.equals(SUI_SEED), "a form the Sui bot itself loads");
      assert.equal(relayEnv(pushEnv({ SOL_RELAY_X_TOKEN: f })).SOL_RELAY_X_TOKEN, undefined);
    }
  });

  it("an inline key (MEME_JITO_PRIVATE_KEY base58 64-byte) is fingerprinted as well as a key file", () => {
    const kp = Buffer.concat([MEME_SEED, ed25519Pub(MEME_SEED)]);
    const env = pushEnv({ MEME_JITO_PRIVATE_KEY: base58Encode(kp), MEME_JITO_PRIVATE_KEY_FILE: undefined, SOL_RELAY_ACCOUNTS: `${ACCOUNTS},${kp.toString("base64")}` });
    assert.equal(relayEnv(env).SOL_RELAY_ACCOUNTS, undefined);
  });

  it("a sidecar value naming a configured key FILE is refused (the writer would read the keypair as its config)", () => {
    assert.equal(writerEnv(pushEnv({ SOL_JITO_SNAPSHOT_CONFIG: SOL_KEYPAIR_FILE })).SOL_JITO_SNAPSHOT_CONFIG, undefined);
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_JITO_SNAPSHOT_CONFIG: SOL_KEYPAIR_FILE })), /SOL_JITO_SNAPSHOT_CONFIG \(KEY_FILE_PATH\)/);
  });

  it("the unambiguous shapes stay refused with no configured key at all: PEM, suiprivkey, a 12-24 word mnemonic in any case", () => {
    const { privateKey } = crypto.generateKeyPairSync("ed25519");
    const pem = privateKey.export({ format: "pem", type: "pkcs8" });
    const words = ["abandon", "ability", "able", "about", "above", "absent", "absorb", "abstract", "absurd", "abuse", "access", "accident"];
    for (const val of [pem, encodeSuiPrivateKey(crypto.randomBytes(32)), words.join(" ").toUpperCase(), encodeURIComponent(words.join(" "))]) {
      assert.equal(relayEnv(baseEnv({ SOL_RELAY_X_TOKEN: val })).SOL_RELAY_X_TOKEN, undefined);
    }
  });
});

describe("W69 r3 R2-F1: legitimate values reach the sidecars (no shape guessing)", () => {
  it("JWT, 64-hex (not a configured key), UUID and %-bearing x-tokens all reach the relay", () => {
    for (const token of [JWT, `Bearer ${JWT}`, HEX64_TOKEN, HEX64_TOKEN.toUpperCase(), uuid(), `tok%en-${uuid()}`, `100%-${HEX64_TOKEN}`]) {
      const env = pushEnv({ SOL_RELAY_X_TOKEN: token });
      assert.equal(relayEnv(env).SOL_RELAY_X_TOKEN, token, token.slice(0, 16));
      assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), env));
    }
  });

  it("Helius, QuickNode, Triton, Alchemy, Jito and x-token-in-query URL formats reach the relay endpoint and the writer's RPC list", () => {
    for (const url of ENDPOINTS) {
      const env = pushEnv({ SOL_RELAY_ENDPOINT: url, SOL_JITO_SNAPSHOT_RPC_URLS: [url, ENDPOINTS[0]].join(",") });
      assert.equal(relayEnv(env).SOL_RELAY_ENDPOINT, url);
      assert.equal(writerEnv(env).SOL_JITO_SNAPSHOT_RPC_URLS, [url, ENDPOINTS[0]].join(","));
      assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), env), url.slice(0, 40));
    }
  });

  it("program / pubkey lists pass, including the host wallet's OWN public key (a key file's publicKey is no fingerprint)", () => {
    const memePub = base58Encode(ed25519Pub(MEME_SEED));
    const accounts = `${ACCOUNTS},${memePub}`;
    const r = relayEnv(pushEnv({ SOL_RELAY_ACCOUNTS: accounts, SOL_RELAY_LOGS_MENTIONS: `${PROGRAMS},${SOL_WALLET}` }));
    assert.equal(r.SOL_RELAY_ACCOUNTS, accounts);
    assert.equal(r.SOL_RELAY_PROGRAMS, PROGRAMS);
    assert.equal(r.SOL_RELAY_LOGS_MENTIONS, `${PROGRAMS},${SOL_WALLET}`);
  });

  it("the host keys ARE fingerprinted (so the passes above are not vacuous)", () => {
    const idx = fleet.collectHostKeyIndex(pushEnv(), { cwd: dir });
    assert.ok(idx.keys >= 5, `parsed ${idx.keys} key readings`);
    assert.deepEqual(idx.unreadable, []);
    assert.equal(fleet.sidecarKeyMaterialReason(SOL_KP.toString("base64"), idx), "CONFIGURED_SIGNING_KEY");
    assert.equal(fleet.sidecarKeyMaterialReason(SOL_WALLET, idx), null, "the wallet's public key is not a fingerprint");
    assert.equal(fleet.sidecarKeyMaterialReason(HEX64_TOKEN, idx), null);
  });
});

describe("W69 r3: refuse loudly, never drop silently", () => {
  const relayKeyB64 = () => SOL_KP.toString("base64");

  it("an own variable refused for any reason fails assertSolanaFeedWiring, naming the variable and never the value", () => {
    const leaks = {
      SOL_RELAY_X_TOKEN: relayKeyB64(),
      SOL_RELAY_ENDPOINT: `${ENDPOINTS[0]}&k=${encodeURIComponent(relayKeyB64())}`,
      SOL_RELAY_PROGRAMS: `${PROGRAMS},${base58Encode(SOL_KP)}`,
      SOL_RELAY_ACCOUNTS: `${ACCOUNTS},${SUI_KEYSTORE_ENTRY}`,
      SOL_RELAY_COMMITMENT: SUI_SEED.toString("hex"),
      SOL_JITO_SNAPSHOT_RPC_URLS: `${ENDPOINTS[2]}#${EVM_KEY.toString("base64url")}`,
      SOL_JITO_SNAPSHOT_CONFIG: SOL_KEYPAIR_FILE,
    };
    for (const [name, val] of Object.entries(leaks)) {
      let err = null;
      try {
        fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ [name]: val }));
      } catch (e) {
        err = e;
      }
      assert.ok(err instanceof fleet.ConfigError, `${name}: refused`);
      assert.match(err.message, new RegExp(`${name} \\((?:CONFIGURED_SIGNING_KEY|KEY_FILE_PATH)\\)`), name);
      assert.ok(!err.message.includes(val) && !err.message.includes(relayKeyB64()), `${name}: the value is never in the message`);
    }
  });

  it("a Telegram token under the x-token is refused loudly too (any filter, not only key material)", () => {
    const tg = [String(123456789), "A".repeat(35)].join(":");
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_RELAY_X_TOKEN: tg })), /SOL_RELAY_X_TOKEN \(TELEGRAM_TOKEN\)/);
  });

  it("fleet.main --run refuses the start (exit USAGE) before any spawn, with the variable named and the value absent", async () => {
    const errs = [];
    const val = relayKeyB64();
    const code = await fleet.main(["--run", "--profile", "eu-solana-push"], { env: pushEnv({ SOL_RELAY_X_TOKEN: val }), stdout: () => {}, stderr: (s) => errs.push(String(s)) });
    assert.equal(code, fleet.EXIT.USAGE);
    assert.match(errs.join(""), /sol_laserstream_relay: SOL_RELAY_X_TOKEN \(CONFIGURED_SIGNING_KEY\)/);
    assert.ok(!errs.join("").includes(val));
  });

  it("the relay needs SOL_RELAY_ENDPOINT, the writer SOL_JITO_SNAPSHOT_RPC_URLS, and a relay feeding sol_jito_bot a subscription", () => {
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_RELAY_ENDPOINT: "" })), /needs SOL_RELAY_ENDPOINT/);
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_JITO_SNAPSHOT_RPC_URLS: " " })), /needs SOL_JITO_SNAPSHOT_RPC_URLS/);
    assert.throws(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_RELAY_PROGRAMS: "", SOL_RELAY_ACCOUNTS: "" })), /subscribes to nothing/);
    assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_RELAY_PROGRAMS: "" })), "accounts alone subscribe");
    assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), pushEnv({ SOL_RELAY_ACCOUNTS: "" })), "programs alone subscribe");
    // a relay serving only meme_jito_bot (no sol_jito_bot bus) needs no account subscription
    const memeOnly = fleet.resolveConfig({ only: ["sol_laserstream_relay", "meme_jito_bot"] });
    assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(memeOnly, baseEnv({ SOL_RELAY_ENDPOINT: ENDPOINTS[1] })));
  });

  it("an unreadable key file is recorded by NAME and does not fail the fleet; the readable keys still guard", () => {
    const env = pushEnv({ STABLE_DEPEG_PRIVATE_KEY_FILE: path.join(dir, "missing.key") });
    const wiring = fleet.assertSolanaFeedWiring(pushCfg(), env);
    assert.deepEqual(wiring.hostKeys.unreadable, ["STABLE_DEPEG_PRIVATE_KEY_FILE"]);
    assert.ok(wiring.hostKeys.keys >= 5);
    assert.ok(!JSON.stringify(wiring).includes("missing.key"), "names only, never a path");
    assert.equal(relayEnv({ ...env, SOL_RELAY_X_TOKEN: relayKeyB64() }).SOL_RELAY_X_TOKEN, undefined);
  });

  it("a provider credential (API key / token / UUID name) is never read as a signing key, even when it is 32 bytes of hex", () => {
    // e.g. YELLOWSTONE_API_KEY=<openssl rand -hex 32> also carried in the relay endpoint's query: not a signing key
    const env = pushEnv({ YELLOWSTONE_API_KEY: HEX64_TOKEN, SOL_GRPC_X_TOKEN: HEX64_TOKEN, SOL_RELAY_ENDPOINT: ENDPOINTS[7] });
    assert.equal(relayEnv(env).SOL_RELAY_ENDPOINT, ENDPOINTS[7]);
    assert.doesNotThrow(() => fleet.assertSolanaFeedWiring(pushCfg(), env));
  });
});
