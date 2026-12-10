// Wave 67 D4 (audit R-073 / REPORT 4.6): the v2.5 keeper's gas cap has no silent default. Unset, a dry run prices at
// DRY_RUN_PRICING_GAS_GWEI and says so; arming refuses until the owner sets a number. The kit never picks it.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadConfig, gasCapProblem, gasCapLine, DRY_RUN_PRICING_GAS_GWEI } from "../../keeper_engine.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");

describe("APEX_MAX_GAS_GWEI has no armed default (Wave 67 D4)", () => {
  test("unset or blank is UNSET (a problem to arm); any explicit value is the owner's and passes", () => {
    assert.throws(() => loadConfig({ APEX_MAX_GAS_GWEI: "  " }), /APEX_MAX_GAS_GWEI/, "whitespace is not a cap: it fails at config");
    for (const env of [{}, { APEX_MAX_GAS_GWEI: "" }, { APEX_MEV_LIVE_ARMED: "1" }]) {
      const c = loadConfig(env);
      assert.equal(c.maxGasGweiSet, false, JSON.stringify(env));
      assert.equal(c.maxGasGwei, DRY_RUN_PRICING_GAS_GWEI, "a dry run still prices");
      assert.match(gasCapProblem(c), /^GAS_CAP_UNSET: APEX_MAX_GAS_GWEI is unset/);
      assert.match(gasCapLine(c), /UNSET: dry-run pricing at 500 gwei; arming is refused until it is set/);
    }
    for (const v of ["2", "0.5", "500", "1000"]) {
      const c = loadConfig({ APEX_MAX_GAS_GWEI: v });
      assert.equal(c.maxGasGweiSet, true);
      assert.equal(c.maxGasGwei, Number(v));
      assert.equal(gasCapProblem(c), null);
      assert.equal(gasCapLine(c), `gas cap APEX_MAX_GAS_GWEI=${Number(v)} gwei (set by the owner)`);
    }
    assert.throws(() => loadConfig({ APEX_MAX_GAS_GWEI: "1001" }), /APEX_MAX_GAS_GWEI/);
    assert.throws(() => loadConfig({ APEX_MAX_GAS_GWEI: "0" }), /APEX_MAX_GAS_GWEI/);
    assert.match(gasCapProblem(null), /GAS_CAP_UNSET/, "no config: refused");
  });

  test("the template ships the cap EMPTY (no number chosen for the owner) and the entry point logs the cap at start", () => {
    const tmpl = fs.readFileSync(path.join(KIT, "env.example"), "utf-8");
    assert.match(tmpl, /^APEX_MAX_GAS_GWEI=$/m);
    assert.doesNotMatch(tmpl, /^APEX_MAX_GAS_GWEI=\S/m);
    const entry = fs.readFileSync(path.join(KIT, "hyperevm_ws_keeper.mjs"), "utf-8");
    assert.match(entry, /const config = loadConfig\(process\.env\);\n\s+say\(`\[keeper v2\.6\] \$\{gasCapLine\(config\)\}`\);/);
  });
});
