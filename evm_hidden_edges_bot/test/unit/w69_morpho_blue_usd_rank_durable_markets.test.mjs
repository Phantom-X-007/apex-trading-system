// W69 (lane-b), fixes two gaps of #834: candidates and markets rank by USD at pinned Morpho oracle prices (exact
// integers), and the discovered CreateMarket list + cursor is durable (atomic write, validated on load, fail closed).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

import * as S from "../../morpho_blue_liq_scanner.mjs";
import { A, BW, BU, CID, COLA, CREATED, E18, E24, HEAD, LOGS_FROM, MKTS, MORPHO, NOW_MS, SCALE, USDC, WETH, cfgFor, cleanupTmp, node, rpcOver, twoCycles } from "./morpho_blue_multi_market_fixture.mjs";

after(cleanupTmp);

describe("W69 Morpho Blue: USD ranking by pinned oracle prices", () => {
  it("ranks the ~$3,000 WETH-loan position above the 2,000 USDC one (raw 18-decimal size says the opposite)", async () => {
    const { second, st } = await twoCycles([node(), node()]);
    assert.equal(second.status, "OK");
    assert.deepEqual(second.candidates.map((c) => c.borrower), [BW, BU]);
    assert.equal(st.usdPx.get(USDC), SCALE);
    assert.equal(st.usdPx.get(WETH), 3_000n * E24);
    assert.equal(second.summary.usdReferences[WETH], MKTS[0].id);
    const [w, u] = second.candidates;
    assert.equal(w.incentiveUsdMicro, (w.plan.incentiveLoanAssets * 3_000n * E24) / SCALE);
    assert.equal(u.incentiveUsdMicro, u.plan.incentiveLoanAssets);
    assert.equal(w.valueUsdMicro, (w.plan.seizedValueLoanAssets * 3_000n * E24) / SCALE);
    assert.ok(w.plan.repaidAssets < u.plan.repaidAssets * 10n ** 12n, "the WETH debt is the smaller raw 18-dec size");
  });
  it("markets: largest USD borrow first; an unpriced loan token ranks after every priced one", async () => {
    const { st } = await twoCycles([node(), node()]);
    // REF $5M, MW 100 WETH = $300k, MU $100k (raw 18-dec size puts MU above MW)
    assert.deepEqual(S.selectMarkets(st, 32), [MKTS[0].id, MKTS[1].id, MKTS[2].id]);
    st.usdPx.delete(WETH);
    assert.deepEqual(S.selectMarkets(st, 32), [MKTS[0].id, MKTS[2].id, MKTS[1].id]);
    assert.deepEqual(S.selectMarkets(st, 1), [MKTS[0].id]);
  });
  it("a reference market needs >= $1M of 6-decimal stable borrow (a fresh market with a hostile oracle cannot price a token)", () => {
    const st = S.createMorphoBlueLiqState();
    for (const m of MKTS) st.markets.set(m.id, { createdBlock: CREATED, params: Object.fromEntries(["loanToken", "collateralToken", "oracle", "irm", "lltv"].map((k, i) => [k, m.params[i]])) });
    st.decimals.set(USDC, 6);
    st.totals.set(MKTS[0].id, S.REF_MIN_BORROW_USD_MICRO - 1n);
    st.totals.set(MKTS[1].id, 1n);
    assert.equal(S.usdReferences(st, CID).size, 0);
    st.totals.set(MKTS[0].id, S.REF_MIN_BORROW_USD_MICRO);
    assert.deepEqual(S.usdReferences(st, CID).get(WETH), [MKTS[0].id]); // qualifying only: trust is resolveUsdPrices'
    st.decimals.set(USDC, 18); // a "stable" that is not 6 decimals is not a micro-USD numeraire
    assert.equal(S.usdReferences(st, CID).size, 0);
    assert.equal(S.usdReferences(st, CID).has(COLA), false);
  });
});

describe("W69 Morpho Blue: the discovered market list is durable", () => {
  it("round trip: a restart resumes from the saved cursor (not the deploy block) with every market known", async () => {
    const cfg = cfgFor();
    await twoCycles([node(), node()], cfg);
    const file = S.marketsFileFor(cfg);
    const text = fs.readFileSync(file, "utf8");
    const doc = JSON.parse(text);
    assert.equal(doc.schema, S.MARKETS_SCHEMA);
    assert.equal(doc.cursor, String(HEAD));
    assert.equal(Object.keys(doc.markets).length, 3);
    LOGS_FROM.length = 0;
    const again = await S.scanMorphoBlueLiq({ cfg, rpc: rpcOver([node(), node()]), nowMs: NOW_MS, cycle: 1, morphoState: {} });
    assert.equal(again.summary.discovery.markets, 3);
    assert.equal(again.summary.discovery.newMarkets, 0);
    assert.ok(LOGS_FROM.length > 0 && LOGS_FROM.every((b) => b > HEAD - 200n), `resumed from ${LOGS_FROM[0]}`);
    const parsed = S.parseMarketList(text, { chainId: CID, morpho: MORPHO, deployBlock: S.MORPHO_BLUE_LIQ_CHAINS[CID].deployBlock });
    assert.equal(S.serializeMarketList(parsed, { chainId: CID, morpho: MORPHO }), text);
    assert.equal(S.loadMarketList(`${file}.missing`, { chainId: CID, morpho: MORPHO, deployBlock: 0n }), null);
  });
  it("a corrupt, tampered or foreign file fails the chain closed (MARKETS_CORRUPT) and is never overwritten", async () => {
    const cfg = cfgFor();
    await twoCycles([node(), node()], cfg);
    const file = S.marketsFileFor(cfg);
    const doc = JSON.parse(fs.readFileSync(file, "utf8"));
    const id = MKTS[1].id;
    const bad = [
      "{not json",
      JSON.stringify({ ...doc, markets: { ...doc.markets, [id]: { ...doc.markets[id], lltv: "770000000000000000" } } }), // id no longer hashes
      JSON.stringify({ ...doc, chainId: 1 }),
      JSON.stringify({ ...doc, cursor: "12" }),
      JSON.stringify({ ...doc, markets: { ...doc.markets, [id]: { ...doc.markets[id], createdBlock: String(HEAD + 1n) } } }),
      JSON.stringify({ ...doc, markets: { ...doc.markets, [id]: { ...doc.markets[id], oracle: "0xABC" } } }),
    ];
    for (const text of bad) {
      fs.writeFileSync(file, text);
      const r = await S.scanMorphoBlueLiq({ cfg, rpc: rpcOver([node(), node()]), nowMs: NOW_MS, cycle: 1, morphoState: {} });
      assert.equal(r.status, "ERROR");
      assert.equal(r.error, "MARKETS_CORRUPT", text.slice(0, 40));
      assert.equal(fs.readFileSync(file, "utf8"), text);
    }
  });
});

describe("W69 Morpho Blue round 2 (Codex REQUEST_CHANGES at f38ba4ea)", () => {
  const OPTS = { chainId: CID, morpho: MORPHO, deployBlock: S.MORPHO_BLUE_LIQ_CHAINS[CID].deployBlock };
  it("a quorum pin one block behind the saved cursor never rewrites the file (MARKETS_PIN_BEHIND_CURSOR); the restart still loads", async () => {
    const cfg = cfgFor();
    await twoCycles([node(), node()], cfg);
    const file = S.marketsFileFor(cfg);
    const doc = JSON.parse(fs.readFileSync(file, "utf8"));
    const id = MKTS[1].id;
    // Codex's case: cursor H+1 and a correctly hashed market created at H+1; both providers pin at H
    const ahead = JSON.stringify({ ...doc, cursor: String(HEAD + 1n), markets: { ...doc.markets, [id]: { ...doc.markets[id], createdBlock: String(HEAD + 1n) } } });
    fs.writeFileSync(file, `${ahead}\n`);
    assert.equal(S.loadMarketList(file, OPTS).cursor, HEAD + 1n, "the loader accepts the saved file");
    const morphoState = {};
    const r = await S.scanMorphoBlueLiq({ cfg, rpc: rpcOver([node(), node()]), nowMs: NOW_MS, cycle: 1, morphoState });
    assert.equal(r.summary.pinnedBlock, HEAD);
    assert.equal(r.summary.discovery.status, "MARKETS_PIN_BEHIND_CURSOR");
    assert.equal(r.summary.discovery.complete, false);
    assert.equal(r.summary.discovery.chunks, 0);
    assert.equal(r.summary.discovery.cursor, HEAD + 1n, "the cursor never moves backwards");
    assert.equal(r.status, "DEGRADED");
    assert.equal(morphoState.blueLiq.get(CID).cursor, HEAD + 1n);
    assert.equal(fs.readFileSync(file, "utf8"), `${ahead}\n`, "the existing file is kept byte for byte");
    const again = await S.scanMorphoBlueLiq({ cfg, rpc: rpcOver([node(), node()]), nowMs: NOW_MS, cycle: 1, morphoState: {} });
    assert.notEqual(again.error, "MARKETS_CORRUPT");
    assert.equal(again.summary.discovery.status, "MARKETS_PIN_BEHIND_CURSOR");
  });
  it("write-time self-check: a market list the loader would reject is never written (MARKETS_SELF_CHECK_FAILED)", () => {
    const file = S.marketsFileFor(cfgFor());
    const st = S.createMorphoBlueLiqState();
    const p = MKTS[1].params;
    st.markets.set(MKTS[1].id, { createdBlock: HEAD + 1n, params: { loanToken: p[0], collateralToken: p[1], oracle: p[2], irm: p[3], lltv: p[4] } });
    st.cursor = HEAD;
    assert.throws(() => S.persistMarketList(file, st, OPTS), (e) => e.code === "MARKETS_SELF_CHECK_FAILED");
    assert.equal(fs.existsSync(file), false, "nothing was written");
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, "previous bytes");
    assert.throws(() => S.persistMarketList(file, st, OPTS), (e) => e.code === "MARKETS_SELF_CHECK_FAILED");
    assert.equal(fs.readFileSync(file, "utf8"), "previous bytes");
    st.cursor = HEAD + 1n; // consistent: written, and it round-trips through the loader
    S.persistMarketList(file, st, OPTS);
    const back = S.loadMarketList(file, OPTS);
    assert.equal(back.cursor, HEAD + 1n);
    assert.equal(back.markets.get(MKTS[1].id).createdBlock, HEAD + 1n);
  });
  it("equal USD borrow: the lower market id wins the scan slot (100 WETH = 300,000 USDC at $3,000)", () => {
    const mkParams = (loan, n) => [loan, COLA, A(0x5000 + n), A(0x13), 860_000_000_000_000_000n];
    const pair = (wethLower) => {
      for (let n = 0; ; n++) {
        const w = mkParams(WETH, n);
        const u = mkParams(USDC, n + 1);
        const [wi, ui] = [S.marketIdOf(w), S.marketIdOf(u)];
        if ((wi < ui) === wethLower) return { w, u, wi, ui };
      }
    };
    for (const wethLower of [true, false]) {
      const { w, u, wi, ui } = pair(wethLower);
      const st = S.createMorphoBlueLiqState();
      for (const [id, q] of [[wi, w], [ui, u]]) st.markets.set(id, { createdBlock: 1n, params: { loanToken: q[0], collateralToken: q[1], oracle: q[2], irm: q[3], lltv: q[4] } });
      st.decimals.set(WETH, 18).set(USDC, 6);
      st.usdPx = new Map([[WETH, 3_000n * E24], [USDC, SCALE]]);
      st.totals.set(wi, 100n * E18).set(ui, 300_000n * 10n ** 6n);
      const low = wi < ui ? wi : ui;
      const high = wi < ui ? ui : wi;
      assert.deepEqual(S.selectMarkets(st, 1), [low], `wethLower=${wethLower}`);
      assert.deepEqual(S.selectMarkets(st, 32), [low, high]);
      // the order does not depend on Map insertion order
      const rev = S.createMorphoBlueLiqState();
      Object.assign(rev, { ...st, totals: new Map([...st.totals].reverse()) });
      assert.deepEqual(S.selectMarkets(rev, 32), [low, high]);
    }
  });
});
