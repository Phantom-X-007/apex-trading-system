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

describe("W69 Morpho Blue rounds 3-4 (Codex at 306fdf88, f86fc61d): the writer's check is the loader; over the limit nothing is written or dropped", () => {
  const OPTS = { chainId: CID, morpho: MORPHO, deployBlock: S.MORPHO_BLUE_LIQ_CHAINS[CID].deployBlock };
  const D = OPTS.deployBlock;
  const LOOKBACK = 72n; // reorgLookbackBlocksFor(2000n), the fixture's block time
  const rng = (seed) => () => { // mulberry32: reproducible random market sets
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const params = (r, n) => ({ loanToken: A(0x1000 + Math.floor(r() * 64)), collateralToken: A(0x2000 + Math.floor(r() * 64)), oracle: A(0x100000 + n), irm: A(0x13),
    lltv: r() < 0.5 ? 860_000_000_000_000_000n : BigInt(Math.floor(r() * 1e15)) });
  const entry = (p, createdBlock) => [S.marketIdOf([p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv]), { createdBlock, params: p }];
  const validFile = (file) => {
    const st = S.createMorphoBlueLiqState();
    st.cursor = D + 10n;
    st.markets.set(...entry({ ...params(rng(1), 1) }, D + 1n));
    S.persistMarketList(file, st, OPTS);
    return fs.readFileSync(file);
  };
  /**
   * The property: whatever persist does, the file on disk loads; the in-memory list never changes (no market is ever
   * dropped from memory); a refusal leaves the old bytes; a written file holds every in-memory market as discovered.
   */
  const check = (file, st, before, label, maxBytes = S.MARKETS_FILE_MAX_BYTES) => {
    const want = new Map(st.markets);
    const cursor = st.cursor;
    let code = null;
    try {
      S.persistMarketList(file, st, { ...OPTS, maxBytes });
    } catch (e) {
      code = e.code;
    }
    assert.deepEqual(st.markets, want, `${label}: no market leaves memory`);
    assert.equal(st.cursor, cursor, label);
    const bytes = fs.readFileSync(file);
    assert.ok(bytes.length <= maxBytes, `${label}: ${bytes.length} bytes`);
    const back = S.loadMarketList(file, { ...OPTS, maxBytes }); // throws MARKETS_CORRUPT if the writer produced something unloadable
    if (code !== null) {
      assert.ok(code === "MARKETS_SELF_CHECK_FAILED" || code === "MARKETS_FILE_TOO_LARGE", `${label}: ${code}`);
      assert.deepEqual(bytes, before, `${label}: refused, old bytes kept`);
      return code;
    }
    assert.equal(back.cursor, st.cursor, label);
    assert.equal(back.markets.size, want.size, `${label}: every market is written`);
    for (const [id, m] of back.markets) assert.deepEqual(m, want.get(id), `${label}: ${id} written as discovered`);
    return "WRITTEN";
  };

  it("property, small random sets (valid, invalid, over a random limit): every file loads, nothing is dropped, a refusal keeps the old bytes", () => {
    const r = rng(8413);
    const seen = { WRITTEN: 0, MARKETS_SELF_CHECK_FAILED: 0, MARKETS_FILE_TOO_LARGE: 0 };
    for (let trial = 0; trial < 200; trial++) {
      const file = S.marketsFileFor(cfgFor());
      const before = validFile(file);
      const st = S.createMorphoBlueLiqState();
      st.cursor = r() < 0.1 ? null : D + BigInt(Math.floor(r() * 50)) - (r() < 0.1 ? 1n : 0n);
      const n = Math.floor(r() * 25);
      for (let i = 0; i < n; i++) {
        const p = params(r, trial * 100 + i);
        if (r() < 0.03) p.lltv = 10n ** 18n; // lltv >= 1: the loader refuses
        if (r() < 0.03) p.oracle = p.oracle.toUpperCase().replace("0X", "0x"); // not lowercase hex
        const [id, m] = entry(p, D + BigInt(Math.floor(r() * 55)) - (r() < 0.05 ? 1n : 0n));
        st.markets.set(r() < 0.03 ? `0x${"ab".repeat(32)}` : id, m); // an id that does not hash its params
      }
      // a random limit around the list's own size (never below the old file, which must stay loadable)
      const size = Buffer.byteLength(S.serializeMarketList(st, OPTS));
      const maxBytes = r() < 0.3 ? Math.max(before.length, Math.floor(size * (0.5 + r()))) : S.MARKETS_FILE_MAX_BYTES;
      seen[check(file, st, before, `trial ${trial}`, maxBytes)]++;
    }
    for (const [k, v] of Object.entries(seen)) assert.ok(v > 5, `${k} exercised: ${JSON.stringify(seen)}`);
  });

  it("exactly at the limit the list is written and reloads byte for byte; one market more keeps the old file and every market in memory", () => {
    const r = rng(0xf86fc61d);
    const file = S.marketsFileFor(cfgFor());
    const st = S.createMorphoBlueLiqState();
    st.cursor = D + 1_000n;
    for (let i = 0; i < 500; i++) st.markets.set(...entry(params(r, i), D + BigInt(i)));
    const text = S.serializeMarketList(st, OPTS);
    const limit = Buffer.byteLength(text);
    assert.equal(check(file, st, null, "at the limit", limit), "WRITTEN");
    assert.equal(fs.readFileSync(file, "utf8"), text);
    assert.equal(S.serializeMarketList(S.loadMarketList(file, { ...OPTS, maxBytes: limit }), OPTS), text, "reloads to the same bytes");
    assert.throws(() => S.loadMarketList(file, { ...OPTS, maxBytes: limit - 1 }), (e) => e.code === "MARKETS_CORRUPT", "the loader applies the same limit");
    const before = fs.readFileSync(file);
    st.markets.set(...entry(params(r, 500), D + 500n));
    st.cursor = D + 1_001n;
    assert.equal(check(file, st, before, "one market over", limit), "MARKETS_FILE_TOO_LARGE");
    assert.equal(st.markets.size, 501);
    assert.throws(() => S.persistMarketList(file, st, { ...OPTS, maxBytes: limit }), (e) => e.code === "MARKETS_FILE_TOO_LARGE" && e.maxBytes === limit && e.bytes > limit);
    assert.equal(check(file, st, before, "limit raised", limit * 2), "WRITTEN", "written in full once the limit is raised");
    assert.equal(S.loadMarketList(file, OPTS).markets.size, 501);
  });

  it("scan over the limit: DEGRADED / MARKETS_FILE_TOO_LARGE every cycle, file kept, candidates still produced; a restart resumes from the old cursor", async () => {
    const cfg = cfgFor();
    const file = S.marketsFileFor(cfg);
    const old = S.createMorphoBlueLiqState();
    old.cursor = CREATED - 1n; // the last good file: written before the three markets were created
    S.persistMarketList(file, old, OPTS);
    const before = fs.readFileSync(file);
    const limit = before.length + 10; // the three-market list does not fit
    const scan = (morphoState, cycle, marketsFileMaxBytes = limit) => S.scanMorphoBlueLiq({ cfg, rpc: rpcOver([node(), node()]), nowMs: NOW_MS, cycle, morphoState, marketsFileMaxBytes });
    const tooLarge = (r, label) => {
      assert.equal(r.summary.discovery.status, "MARKETS_FILE_TOO_LARGE", label);
      assert.equal(r.status, "DEGRADED", label);
      assert.equal(r.summary.discovery.marketsFileTooLarge.maxBytes, limit, label);
      assert.ok(r.summary.discovery.marketsFileTooLarge.bytes > limit, label);
      assert.deepEqual(fs.readFileSync(file), before, `${label}: the last good file is kept byte for byte`);
    };
    const morphoState = {};
    const first = await scan(morphoState, 1);
    tooLarge(first, "cycle 1");
    const second = await scan(morphoState, 2);
    tooLarge(second, "cycle 2");
    const st = morphoState.blueLiq.get(CID);
    assert.deepEqual([...st.markets.keys()].sort(), MKTS.map((m) => m.id).sort(), "every discovered market stays in memory");
    assert.equal(st.cursor, HEAD, "discovery itself is complete through the pin");
    assert.deepEqual(second.candidates.map((c) => c.borrower), [BW, BU], "candidates are still produced");
    // restart: the old file loads and discovery resumes from ITS cursor (re-reads, loses nothing)
    LOGS_FROM.length = 0;
    const restarted = {};
    const again = await scan(restarted, 1);
    assert.equal(LOGS_FROM[0], CREATED - 1n + 1n - LOOKBACK, `resumed from ${LOGS_FROM[0]}`);
    assert.equal(again.summary.discovery.newMarkets, 3);
    assert.equal(restarted.blueLiq.get(CID).markets.size, 3);
    tooLarge(again, "after restart");
    // the owner raises the limit: the next cycle writes the full list even with no new chunk, and the chain recovers
    const raised = await scan(restarted, 2, S.MARKETS_FILE_MAX_BYTES);
    assert.equal(raised.summary.discovery.marketsFileTooLarge, undefined);
    assert.notEqual(raised.summary.discovery.status, "MARKETS_FILE_TOO_LARGE");
    assert.notEqual(raised.status, "DEGRADED");
    const back = S.loadMarketList(file, OPTS);
    assert.equal(back.cursor, HEAD);
    assert.equal(back.markets.size, 3);
  });

  it("the loader and the writer share one size check: bytes one over the cap are refused by both", () => {
    const over = Buffer.alloc(S.MARKETS_FILE_MAX_BYTES + 1, 0x20);
    assert.throws(() => S.marketListFromBytes(over, OPTS), (e) => e.code === "MARKETS_CORRUPT" && /size cap/.test(e.message));
    assert.throws(() => S.marketListFromBytes(Buffer.alloc(11, 0x20), { ...OPTS, maxBytes: 10 }), (e) => e.code === "MARKETS_CORRUPT" && /10-byte/.test(e.message));
    assert.throws(() => S.marketListFromBytes("{}", OPTS), (e) => e.code === "MARKETS_CORRUPT", "a string is not bytes");
  });
});
