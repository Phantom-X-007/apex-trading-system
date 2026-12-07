/**
 * W69 status truth (Lane B): keepers_evm/evm_status_mode.mjs is the one mode vocabulary every EVM bot writes. The values
 * are the ones apex/app/kill_status.py reads (`mode` prefix LIVE_ARMED = armed, DRY_RUN = disarmed).
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { EVM_STATUS_MODE_ARMED, EVM_STATUS_MODE_DISARMED, evmStatusModeFields } from "../../evm_status_mode.mjs";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");

describe("W69 shared EVM status mode fields", () => {
  it("an open live session is armed; anything else is disarmed, with the disarmed plane's own constants", () => {
    assert.deepEqual(evmStatusModeFields({ execute() {} }), { mode: "LIVE_ARMED_EOA_SIGNER", liveBroadcastCapable: true, liveArmedFlag: true });
    for (const none of [null, undefined, false]) {
      assert.deepEqual(evmStatusModeFields(none), { mode: "DRY_RUN_SIMULATION_ONLY", liveBroadcastCapable: false, liveArmedFlag: false });
    }
    // only a literal true constant is honoured on the disarmed side; a truthy string never claims broadcast capability
    assert.equal(evmStatusModeFields(null, { disarmedBroadcastCapable: "1" }).liveBroadcastCapable, false);
    assert.deepEqual([EVM_STATUS_MODE_ARMED, EVM_STATUS_MODE_DISARMED], ["LIVE_ARMED_EOA_SIGNER", "DRY_RUN_SIMULATION_ONLY"]);
  });

  it("the app's kill panel classifies both values (prefixes from apex/app/kill_status.py)", () => {
    const src = fs.readFileSync(path.join(REPO, "apex", "app", "kill_status.py"), "utf8");
    const prefixes = (name) => [...src.match(new RegExp(`${name}[^=]*=\\s*\\(([^)]*)\\)`))[1].matchAll(/"([A-Z_]+)"/g)].map((m) => m[1]);
    assert.ok(prefixes("_ARMED_MODE_PREFIXES").some((p) => EVM_STATUS_MODE_ARMED.startsWith(p)));
    assert.ok(prefixes("_DISARMED_MODE_PREFIXES").some((p) => EVM_STATUS_MODE_DISARMED.startsWith(p)));
  });
});
