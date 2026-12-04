/**
 * W62 B2 (Lane B): deploy/fleet_supervisor.mjs hands each EVM bot only its OWN key variables.
 *
 *   node --test tests/node/w62_evm_child_key_env.test.mjs
 *
 * Before W62 the five EVM relay bots' policy admitted every /^APEX_EVM_/ and /^FLASHBOTS_/ secret, so the shared
 * APEX_EVM_OPERATOR_PRIVATE_KEY (and the shared relay auth key) reached all five children. Now a child receives its own
 * <PREFIX>_PRIVATE_KEY[_FILE] / <PREFIX>_RELAY_AUTH_KEY[_FILE] only; the key-free shared endpoint lists
 * APEX_EVM_RELAYS_<chainId> / APEX_EVM_SEQUENCER_URLS_<chainId> still reach every EVM bot, even with a credentialed URL.
 * Pure buildChildEnv() calls: no child process, no network, nothing armed. Values are synthetic, joined at runtime.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import * as fleet from "../../deploy/fleet_supervisor.mjs";

const j = (...p) => p.join("");
const hex = (b) => j("0x", b.repeat(32));
const EVM = { keepers_evm: "KEEPER", evm_hidden_edges_bot: "HIDDEN_EDGES", univ4_fluid_bot: "UNIV4_FLUID", oracle_rebase_bot: "ORACLE_REBASE", stablecoin_depeg_bot: "STABLE_DEPEG" };
const SHARED_KEYS = {
  APEX_EVM_OPERATOR_PRIVATE_KEY: hex("e1"), APEX_EVM_OPERATOR_PRIVATE_KEY_FILE: "/etc/apex/keys/evm_operator.hex",
  APEX_EVM_RELAY_AUTH_KEY: hex("e2"), APEX_EVM_RELAY_AUTH_KEY_FILE: "/etc/apex/keys/evm_relay.hex",
  FLASHBOTS_SIGNER_KEY: hex("e3"), FLASHBOTS_AUTH_KEY: hex("e4"),
};
const ownKeys = (P, i) => ({
  [`${P}_PRIVATE_KEY_FILE`]: `/etc/apex/keys/${P.toLowerCase()}.hex`, [`${P}_PRIVATE_KEY`]: hex(`a${i}`),
  [`${P}_RELAY_AUTH_KEY_FILE`]: `/etc/apex/keys/${P.toLowerCase()}_relay.hex`, [`${P}_RELAY_AUTH_KEY`]: hex(`b${i}`),
});
const ENDPOINTS = {
  APEX_EVM_RELAYS_1: j("flashbots=https://", "relay.example.invalid/", "0123456789abcdef0123456789abcdef"),   // credentialed value
  APEX_EVM_SEQUENCER_URLS_8453: j("https://", "seq.example.invalid/v2/", "K".repeat(24)),
};
const specOf = (id) => [...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET].find((s) => s.id === id);

describe("W62 B2: per-bot EVM key env", () => {
  const host = { ...SHARED_KEYS, ...ENDPOINTS, NODE_ENV: "production" };
  Object.values(EVM).forEach((P, i) => Object.assign(host, ownKeys(P, i)));

  for (const [id, P] of Object.entries(EVM)) {
    it(`${id} receives its own ${P}_* keys and no shared or sibling key`, () => {
      const spec = specOf(id);
      assert.ok(spec, id);
      const child = fleet.buildChildEnv(host, spec, { fleetLiveArmed: false });
      for (const [k, v] of Object.entries(ownKeys(P, Object.values(EVM).indexOf(P)))) assert.equal(child[k], v, `${id} keeps ${k}`);
      for (const k of Object.keys(SHARED_KEYS)) assert.ok(!Object.hasOwn(child, k), `${id} must not receive ${k}`);
      for (const other of Object.values(EVM).filter((x) => x !== P)) {
        const leaked = Object.keys(child).filter((k) => k.startsWith(`${other}_`) && fleet.isSecretEnvName(k));
        assert.deepEqual(leaked, [], `${id} must not receive ${other}'s keys`);
      }
      for (const [k, v] of Object.entries(ENDPOINTS)) assert.equal(child[k], v, `${id} keeps the shared endpoint list ${k}`);
      assert.equal(child.NODE_ENV, "production");
    });
  }

  it("the shared EVM key names are admitted by no production policy at all", () => {
    for (const [id, policy] of Object.entries(fleet.CHILD_SECRET_POLICIES)) {
      for (const [k, v] of Object.entries(SHARED_KEYS)) assert.equal(fleet.childEnvAdmits(k, v, policy), false, `${id} admits ${k}`);
    }
  });
});
