/**
 * W69: the committed stablecoin_depeg_bot routes (stablecoin_depeg_bot/targets/depeg_routes.json) against the existing
 * owner route machinery, scripts/generate_bot_routes.mjs (unchanged). Fed the committed pools file (+ the on-chain fee
 * tiers recorded in depeg_routes.provenance.json, which the pools file does not carry) and #776's owner book (+ the
 * verified SwapRouter02 / flash providers / floors from the same provenance), the generator's own draftDepeg must
 * produce "ready" drafts whose steps, flash leg and profit fields equal the committed Curve x UniV3 routes in both
 * directions. The LitePSM redeem draft stays needs_owner (buyGem takes fixed amounts), which is why the committed PSM
 * route is the fixed-size DAI-borrow form. Offline: no network, no env, no writes.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { generateForBot } from "../../scripts/generate_bot_routes.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const read = (f) => JSON.parse(fs.readFileSync(path.join(ROOT, "stablecoin_depeg_bot", "targets", f), "utf8"));
const ROUTES = read("depeg_routes.json");
const POOLS = read("depeg_pools.json");
const BOOK = read("owner_book.tokens.json");
const PROV = read("depeg_routes.provenance.json");
const ALLOW = read("token_allowlist.json");

function ownerBook() {
  const book = structuredClone(BOOK);
  for (const [cid, chain] of Object.entries(book.chains)) {
    const v = PROV.facts.venues[cid];
    chain.uniV3Router = v.swapRouter02;
    chain.flashProviders = { MORPHO: v.MORPHO, BALANCER: v.BALANCER };
    chain.minProfit = {};
    for (const t of Object.values(chain.tokens)) {
      t.priceUsd = "1";
      chain.minProfit[t.address] = (10n ** BigInt(t.decimals)).toString();
    }
  }
  book.depegTokenAllowlist = ALLOW;
  return book;
}
const botConfig = POOLS.map((s) => (s.clmm ? { ...s, clmm: { ...s.clmm, feePips: Number(PROV.facts.pools[s.opportunityId].clmmFeePips) } } : s));

for (const direction of ["CURVE_TO_CLMM", "CLMM_TO_CURVE"]) {
  test(`scripts/generate_bot_routes.mjs drafts the committed ${direction} routes exactly`, () => {
    const candidates = POOLS.filter((s) => s.routeKind === "CURVE_CLMM_ARB").map((s) => ({ opportunityId: s.opportunityId, chainId: s.chainId, routeKind: s.routeKind, direction, flashLoanSource: "MORPHO_BLUE_0BP", optimalFlashUsdMicro: "25000000000" }));
    const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates, botConfig, ownerBook: ownerBook() });
    assert.equal(res.drafts.length, 4);
    for (const d of res.drafts) {
      assert.equal(d.status, "ready", `${d.key}: ${d.reason ?? JSON.stringify(d.needsOwner)}`);
      const committed = ROUTES[`${d.key}:${direction}`];
      assert.deepEqual(d.route.steps, committed.steps, `${d.key} steps`);
      for (const f of ["chainId", "path", "profitToken", "profitTokenDecimals", "profitTokenPriceUsd", "minProfit", "flashUsdMicroToRaw"]) assert.deepEqual(d.route[f], committed[f], `${d.key} ${f}`);
      assert.deepEqual([d.route.flash.loanToken, d.route.flash.amount], [committed.flash.loanToken, committed.flash.amount]);
      // the committed flash leg is one of the verified 0 bp lenders, the rest are sizing alternates
      const forms = { [committed.flash.kind]: committed.flash.provider, ...Object.fromEntries(Object.entries(committed.flashLenders).map(([k, v]) => [k, v.provider])) };
      assert.equal(forms.MORPHO, d.route.flash.provider);
    }
  });
}

test("the generator's LitePSM REDEEM draft needs owner-fixed buyGem amounts (the committed route fixes them)", () => {
  const psm = POOLS.find((s) => s.routeKind === "PSM_DEX_ARB");
  const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates: [{ opportunityId: psm.opportunityId, chainId: 1, routeKind: "PSM_DEX_ARB", direction: "REDEEM_VIA_PSM", psmProtocol: "SKY_LITE_PSM", dexKind: "clmm_1bp", flashLoanSource: "MORPHO_BLUE_0BP" }], botConfig, ownerBook: ownerBook() });
  assert.equal(res.drafts[0].status, "needs_owner");
  assert.ok(res.drafts[0].needsOwner.some((n) => /gemAmt/.test(n.field)));
  const committed = ROUTES[`${psm.opportunityId}:REDEEM_VIA_PSM`].steps[0];
  assert.ok(BigInt(committed.gemAmt) > 0n && BigInt(committed.amountIn) > 0n);
});
