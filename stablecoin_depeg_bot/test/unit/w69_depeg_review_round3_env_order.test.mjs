// W69 (lane-b) #820 cross-vendor review round 2 (Codex @ 8e5f5586): with the process environment already arming the run
// and already fixing an empty scan URL list, the default CLI path read stablecoin_depeg_bot/.env BEFORE refusing the
// armed start. A list the process env already sets is final (loadEnvFile only fills UNSET keys), so it is refused before
// .env is read. A list .env could still supply is left to the full check after loading it.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { armedEnv, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { main } from "../../depeg_runner.mjs";

const EXECUTOR = `0x${"e6".repeat(20)}`;
const LIVE = ["https://rpc-alpha.invalid/v1", "https://rpc-beta.invalid/v1"];

async function runWithProcessEnv(extra, { dotenv = null, unset = [] } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-depeg-envorder-"));
  const saved = { ...process.env };
  const realRead = fs.readFileSync;
  const envReads = [];
  fs.readFileSync = function spy(file, ...rest) {
    if (String(file).replace(/\\/g, "/").endsWith("stablecoin_depeg_bot/.env")) {
      envReads.push(String(file));
      if (dotenv !== null) return dotenv; // a fake .env served to loadEnvFile (no file is written)
    }
    return realRead.call(this, file, ...rest);
  };
  const realFetch = globalThis.fetch;
  let fetches = 0;
  globalThis.fetch = async () => { fetches += 1; throw new Error("offline test: no network"); };
  try {
    const env = armedEnv("STABLE_DEPEG", {
      keyFile: writeKeyFile(dir), chainId: 1, executor: EXECUTOR,
      extra: { STABLE_DEPEG_LIVE_RPC_URLS_1: LIVE.join(","), STABLE_DEPEG_STATE_DIR: path.join(dir, "state"), APEX_NAPI_DISABLE: "1", ...extra },
    });
    for (const k of Object.keys(process.env)) if (k.startsWith("STABLE_DEPEG_")) delete process.env[k];
    for (const [k, v] of Object.entries(env)) if (v === undefined) delete process.env[k]; else process.env[k] = v;
    for (const k of unset) delete process.env[k];
    let out = "";
    const code = await main(["--once"], { now: () => 1_800_000_000_000, stdout: { write: (s) => { out += s; } }, live: { lockDir: path.join(dir, "locks"), haltFiles: [] } });
    return { code, out, envReads, fetches, statusWritten: fs.existsSync(path.join(dir, "state", "keeper_status.json")) };
  } finally {
    fs.readFileSync = realRead;
    globalThis.fetch = realFetch;
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("#820 review round 2: the armed scan-host refusal comes before the .env file is read", () => {
  it("process env sets both scan lists empty: refused ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS with 0 .env reads, 0 requests, no status", async () => {
    const r = await runWithProcessEnv({ STABLE_DEPEG_ETH_RPC_URLS: "", STABLE_DEPEG_RPC_URLS: "" });
    assert.equal(r.code, 2, r.out);
    assert.match(r.out, /LIVE_ARMED_REFUSED: live preflight failed \(ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 0 distinct/);
    assert.deepEqual(r.envReads, [], ".env was read before the refusal");
    assert.equal(r.fetches, 0);
    assert.equal(r.statusWritten, false);
  });

  it("process env sets ONE scan host: refused before .env is read", async () => {
    const r = await runWithProcessEnv({ STABLE_DEPEG_ETH_RPC_URLS: "https://scan-only.invalid/rpc" });
    assert.equal(r.code, 2, r.out);
    assert.match(r.out, /ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 1 distinct/);
    assert.deepEqual(r.envReads, []);
  });

  it("scan lists NOT set in the process env (.env could supply them): the early check stays out of the way, the full check refuses after .env", async () => {
    const r = await runWithProcessEnv({});
    assert.equal(r.code, 2, r.out);
    assert.match(r.out, /ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 0 distinct/);
    assert.equal(r.envReads.length, 1, "the .env file is consulted when it could still supply the list");
    assert.equal(r.fetches, 0);
  });

  it("Codex round-3 repro: the chain list is unset in the process env and .env selects Base: no early Ethereum refusal; .env decides", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-depeg-envorder-base-"));
    try {
      const base = armedEnv("STABLE_DEPEG", { keyFile: writeKeyFile(dir), chainId: 8453, executor: EXECUTOR, extra: {
        STABLE_DEPEG_LIVE_RPC_URLS_8453: LIVE.join(","), STABLE_DEPEG_BASE_RPC_URLS: "https://base-a.invalid/rpc,https://base-b.invalid/rpc",
      } });
      const dotenv = Object.entries(base)
        .filter(([k, v]) => v !== undefined && /^STABLE_DEPEG_LIVE_CHAIN_IDS$|_8453$|^STABLE_DEPEG_BASE_RPC_URLS$/.test(k))
        .map(([k, v]) => `${k}=${v}`).join("\n");
      const r = await runWithProcessEnv({ STABLE_DEPEG_ETH_RPC_URLS: "https://scan-only.invalid/rpc" }, { dotenv, unset: ["STABLE_DEPEG_LIVE_CHAIN_IDS"] });
      assert.equal(r.envReads.length, 1, ".env must be consulted when it can still set the armed chain list");
      assert.doesNotMatch(r.out, /chain 1: 1 distinct/, r.out);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
