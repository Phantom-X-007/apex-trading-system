/**
 * W62 B2 (Lane B): deploy/fleet_supervisor.mjs never hands sol_jito_bot's key to meme_jito_bot.
 *
 *   node --test tests/node/w62_meme_child_key_env.test.mjs
 *
 * Before W62 both Solana bots admitted /^APEX_SOL_/, so the meme sniper (third-party swap API, Token-2022 mints) received
 * the arb bot's APEX_SOL_PRIVATE_KEY. Now meme_jito_bot receives only its own MEME_JITO_* secrets plus the shared Solana
 * provider credentials (JITO_* / HELIUS_* / TRITON_*); sol_jito_bot keeps APEX_SOL_* and never sees MEME_JITO_PRIVATE_KEY.
 * Pure buildChildEnv() calls: no child process, no network, nothing armed. Values are synthetic, joined at runtime.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";

const j = (...p) => p.join("");
const arr = (n) => j("[", Array(64).fill(String(n)).join(","), "]");
const HOST = {
  APEX_SOL_PRIVATE_KEY: arr(7), APEX_SOL_KEYPAIR_FILE: "/etc/apex/keys/sol_jito.json",
  MEME_JITO_PRIVATE_KEY: arr(8), MEME_JITO_PRIVATE_KEY_FILE: "/etc/apex/keys/meme_jito.json",
  HELIUS_API_KEY: j("hel", "H".repeat(24)), JITO_BLOCK_ENGINE_URL: "https://mainnet.block-engine.jito.wtf", NODE_ENV: "production",
};
const specOf = (id) => [...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET].find((s) => s.id === id);

describe("W62 B2: Solana per-bot key env", () => {
  it("meme_jito_bot receives its own MEME_JITO_PRIVATE_KEY[_FILE] and never APEX_SOL_*", () => {
    const child = fleet.buildChildEnv(HOST, specOf("meme_jito_bot"), { fleetLiveArmed: false });
    assert.equal(child.MEME_JITO_PRIVATE_KEY, HOST.MEME_JITO_PRIVATE_KEY);
    assert.equal(child.MEME_JITO_PRIVATE_KEY_FILE, HOST.MEME_JITO_PRIVATE_KEY_FILE);
    assert.ok(!Object.hasOwn(child, "APEX_SOL_PRIVATE_KEY"), "the arb bot's key must not reach the meme sniper");
    assert.ok(!Object.hasOwn(child, "APEX_SOL_KEYPAIR_FILE"));
    assert.equal(child.HELIUS_API_KEY, HOST.HELIUS_API_KEY, "shared provider credentials still reach it");
    assert.equal(child.JITO_BLOCK_ENGINE_URL, HOST.JITO_BLOCK_ENGINE_URL);
  });

  it("sol_jito_bot keeps its APEX_SOL_* key and never receives the meme key", () => {
    const child = fleet.buildChildEnv(HOST, specOf("sol_jito_bot"), { fleetLiveArmed: false });
    assert.equal(child.APEX_SOL_PRIVATE_KEY, HOST.APEX_SOL_PRIVATE_KEY);
    assert.equal(child.APEX_SOL_KEYPAIR_FILE, HOST.APEX_SOL_KEYPAIR_FILE);
    assert.ok(!Object.hasOwn(child, "MEME_JITO_PRIVATE_KEY") && !Object.hasOwn(child, "MEME_JITO_PRIVATE_KEY_FILE"));
  });

  it("no production policy other than sol_jito_bot's admits APEX_SOL_*", () => {
    for (const [id, policy] of Object.entries(fleet.CHILD_SECRET_POLICIES)) {
      assert.equal(fleet.childEnvAdmits("APEX_SOL_PRIVATE_KEY", HOST.APEX_SOL_PRIVATE_KEY, policy), id === "sol_jito_bot", id);
    }
  });
});
