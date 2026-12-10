/**
 * APEX W69 (Lane B) — Compound v3 (Comet) borrower discovery + 2-provider health scan on Ethereum (1), Base (8453) and
 * Arbitrum (42161). READ-ONLY: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false).
 *
 * Comet source cited at compound-finance/comet @ f766f515 (contracts/CometWithExtendedAssetList.sol "CWEAL",
 * contracts/CometMainInterface.sol "CMI"). A Comet account borrows when its base principal goes negative:
 *   withdrawBase (CWEAL:976-1004) emits Withdraw(src indexed, to indexed, amount) (CMI:39, CWEAL:998): borrower = src
 *   supplyBase (CWEAL:754-776) emits Supply(from indexed, dst indexed, amount) (CMI:37, CWEAL:771): dst (a repayment)
 *   absorbInternal (CWEAL:1056-1112) emits AbsorbDebt(absorber indexed, borrower indexed, ...) (CMI:46, CWEAL:1107)
 * Discovery reuses the W69 durable borrower index (evm_hidden_edges_bot/morpho_borrower_indexer.mjs) with this event
 * profile (`shapes`: one eth_getLogs, a topic0 OR-list of the three, borrower = topic1 / topic2 / topic2), one index
 * file per Comet, each range read on >= 2 distinct providers that must agree and confirm the pin (quorumBorrowLogs),
 * durable cursor, reorg re-read; a borrower whose pinned, quorum-agreed borrowBalanceOf (CWEAL:1233) is 0 is pruned.
 * Residual (documented, not guessed): transferBase (CWEAL:866-901) can open a borrow with no Withdraw / Supply event
 * (it emits Transfer(src, 0, ...) only when src had a supply). Such an account is found once it emits any of the three.
 *
 * Per cycle, per chain (state transitions):
 *   CONFIG   (r2) a chain whose provider list (KEEPER_COMPOUND_V3_RPC_URLS_<id>, else KEEPER_AAVE_V3_RPC_URLS_<id>) names
 *            < 2 distinct providers (or a URL its client refuses) is refused ALONE: RPC_PROVIDERS_INSUFFICIENT (or the
 *            client's code) every cycle, no I/O, no candidates; the other chains and the rest of the keeper run
 *   LOAD     the stored borrowers and index cursor of every Comet (local files; a corrupt / foreign / symlinked file ->
 *            INDEX_ERROR)
 *   PIN      openScanQuorum: every provider's head in ONE parallel round; < 2 fresh answers, a stale or future head, a
 *            hash disagreement or a stale pin -> that code, no candidates (fail closed for the whole chain)
 *   CURSOR   (r2, r3: the Aave scan's checks (#830 r3), over every Comet) each Comet's index file stores, in the same
 *            atomic save as its cursor, its anchor: the agreed pin { block, hash } its committed range was confirmed on.
 *            Checked in order over all Comets, each -> no candidates on the chain and a reconciling index run at once:
 *              pin below a cursor                                       -> INDEX_AHEAD_OF_HEAD
 *              a file says `reconciling` (reorg evidence persisted)     -> RECONCILING_INDEX
 *              a cursor with no anchor (unknown ancestry, pre-r3 file)  -> CURSOR_UNANCHORED
 *              pin at an anchor's height with another hash, or below an anchor, or past it while the scan providers
 *              name another hash for the anchor block (one eth_getBlockByNumber per provider per distinct anchor, in
 *              the same round as the health batch)                       -> REORG_BELOW_CURSOR
 *            r4 (#830 r4's fix): the refusal itself persists the evidence into every indexed Comet's file
 *            (markReorgEvidence, synchronous atomic saves) BEFORE the scan returns, whatever pass is in flight or
 *            queued; that pass never writes a flag back off, and a pass pinned before newer evidence clears no Comet,
 *            even one it reaches only after it (every run of a pass shares the pass's evidence sequence).
 *            RECONCILING_INDEX (already on disk) records nothing.
 *            A reconciling run (indexer `reconcile`) first saves `reconciling: true` into each indexed Comet's file,
 *            then re-reads its reorg window (rewinding through the lookback when the pin is below the cursor); only a
 *            chunk agreed by >= 2 providers confirming the pin's hash clears it, in the save that moves cursor and
 *            anchor. A failed, short or interrupted re-read (DISCOVERY_BEHIND, RANGE_LIMIT_AT_FLOOR, a crash, a
 *            restart) leaves it set: candidates return only after an agreed re-read past the fork point
 *   HEALTH   ONE pinned callMany: per Comet baseToken() (must equal the verified one, else COMET_WIRING_CHANGED for that
 *            Comet), baseTokenPriceFeed(), numAssets() and getAssetInfo(0..23) (MAX_ASSETS_FOR_ASSET_LIST, CWEAL:109; i >= numAssets reverts
 *            BadAsset, AssetList.sol:175); per borrower isLiquidatable (CWEAL:418) + borrowBalanceOf. Any row that
 *            differs between providers -> SCAN_STATE_MISMATCH, no candidates. A row that reverted or does not decode is
 *            `unreadable`, never a candidate; isLiquidatable true with borrowBalanceOf 0 is `inconsistent`, never one.
 *   COLLATERAL only when there are candidates: ONE more pinned callMany of userCollateral(account, asset) (CometStorage
 *            :72) for every asset of the candidate's Comet (every row agreed by >= 2 providers, else that code)
 *   INDEX    in the background (never awaited by the cycle, at most one run in flight per chain, at most one start per
 *            INDEX_EVERY_MS; r4: an ordinary run starts only once the pin's ancestry holds every anchor): each Comet's
 *            log index advanced to the same pin, zero-debt borrowers pruned.
 * Latency: 2 parallel rounds per provider when nothing is liquidatable (head, health), 3 with candidates; the log index
 * never sits on the cycle's path. Output: candidates (a disarmed target list with no livePlan: the keeper runner records
 * them in keeper_status.json only). Failure modes: provider down / lying / lagging -> no candidates this cycle; crash
 * mid-index -> the file holds the last agreed range; index behind head (backfill) -> known borrowers only.
 *
 * DISCOVERY_RULES (restack + pre-review hardening with the rules the #830 / #833 / #842 / #874 reviews enforced; the ONE
 * place they are written down — the code below cites them by number):
 *   R1 PIN      Every state read is pinned by the agreed head's HASH (openScanQuorum: EIP-1898 { blockHash,
 *               requireCanonical: true } Multicall3 batches that attest chain id / number / timestamp / BASEFEE). The
 *               one read that cannot be (the anchor block's hash, eth_getBlockByNumber) counts for a provider only when
 *               quorum.confirmPin(p) succeeds AFTER its reply landed (anchorsOnPinnedChain); otherwise it is no answer.
 *   R2 ANSWERS  No reply-classification rule of its own: the anchor read maps the shared classifyProviderOutcome (#842):
 *               a well-formed JSON-RPC error at any HTTP status is an ANSWER (it refuses: CURSOR_ANSWER_MISMATCH), every
 *               answer must name the same hash, and >= 2 DISTINCT providers (rpcProviderKey identity) must confirm.
 *               Every pinned batch (health, verify, and the index's prune reads) runs with strictAnswers: one
 *               provider's confirmed error answer refuses it as SCAN_STATE_MISMATCH, never outvoted by two agreeing rows.
 *               A chain whose configured providers are fewer than 2 distinct identities is refused alone.
 *   R7 BUCKETS  The scan is never on the existing live.execute path (keeper_runner starts it alongside and awaits it only
 *               for the status document). Per Comet, every scanned account lands in exactly ONE bucket (the `ledger`,
 *               a property-tested invariant): healthy (isLiquidatable false), or flagged = live + dead + refused:
 *                 live     isLiquidatable true, cross-checked (R9) and holding seizable collateral: a candidate;
 *                 dead     cross-checked liquidatable with no seizable collateral (NO_COLLATERAL: absorb adds nothing);
 *                 refused  a closed-list code (ACCOUNT_REFUSAL_CODES): an unreadable row, an impossible row, a Comet
 *                          whose wiring / asset list / accounting views fail, an unreadable price or collateral row, an
 *                          accounting mismatch, or past the per-chain candidate cap (OVER_CANDIDATE_CAP).
 *               Chain status (closed list, SCAN_STATUS_CODES): a refusal code (no candidates) or, after a scan,
 *               DEGRADED (any refused account, a Comet not OK, an index run that failed), BACKFILL_IN_PROGRESS (a Comet
 *               whose log coverage is not complete through the agreed pin: no index yet, or a durable cursor more than
 *               two index intervals behind it, e.g. a backfill cut short by its chunk budget), else OK.
 *   R8 INPUTS   JSON from disk (index files, loaded by the shared indexer under INDEX_FILE_MAX_BYTES: a full Comet of
 *               MAX_BORROWERS_PER_COMET accounts is tested to fit) and from providers is type-checked before any regex;
 *               provider values are never String()-ed. No provider text reaches the status file: errors become their
 *               closed-list code (anything else SCAN_ERROR / INDEX_ERROR) and `error` holds only text this module
 *               composes from its own numbers and names. Nothing throws out of the runner cycle (the source catches all).
 *   R9 PRICES   Liquidatable = Comet.isLiquidatable at the pin AND the protocol's own accounting recomputed from pinned
 *               reads of that same block (cometLiquidity: userBasic, totalsBasic().baseBorrowIndex, baseScale,
 *               getPrice of the base and every asset in assetsIn, userCollateral, getAssetInfo liquidateCollateralFactor;
 *               exact BigInt with Comet's own scaling, CWEAL:418-453, CometCore.sol:79-99), and borrowBalanceOf (accrued)
 *               >= the present value at the stored index. A refused price read is PRICE_UNREADABLE: no configured or
 *               cached value ever stands in, and nothing from an earlier pin is reused.
 * Memory (r2): every RPC reply is stream-read under COMPOUND_V3_MAX_RPC_RESPONSE_BYTES (the Aave scan's capped client,
 * aaveV3Rpc); a larger Withdraw / Supply / AbsorbDebt log reply is refused (RPC_RESPONSE_TOO_LARGE) and its range halved
 * down to the indexer's floor (RANGE_LIMIT_AT_FLOOR, cursor unchanged), so transient memory is bounded by the cap x
 * in-flight replies, never by the reply size. Restart (r3, r4): every anchor and reconciling flag is on disk, written
 * before the refusing scan returns, so a fresh process applies the same refusals before its first index run lands;
 * nothing reorg-related lives only in memory.
 */
import path from "node:path";

import {
  borrowersForMarket, loadBorrowerIndex, markReorgEvidence, reorgEvidenceSeqNow, reorgLookbackBlocksFor, runBorrowerIndexer,
} from "../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";
import {
  SafetyError, classifyProviderOutcome, defineFn, eventTopic, openScanQuorum, quantityToBig, rpcProviderKey, toQuantity,
} from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { AAVE_V3_MAX_RPC_RESPONSE_BYTES, aaveV3Rpc } from "./aave_v3_borrower_scan.mjs";

export const COMPOUND_V3_SCAN_SCHEMA = "apex.keepers_evm.compound_v3_borrower_scan.v1";
export const LIVE_BROADCAST_CAPABLE = false;

/**
 * Every Comet on these chains. Sources (checked 2026-12-09): compound-finance/comet @ f766f515
 * deployments/{mainnet,base,arbitrum}/<market>/roots.json `comet`; on chain, two public providers per chain answered
 * the same baseToken(), numAssets() and every getAssetInfo(i) at one block (the base token is stored here and re-checked
 * every cycle). startBlock = first block with code at the Comet proxy (eth_getCode bisection on one archive provider,
 * then code at startBlock and none at startBlock - 1 confirmed on a second one). No Comet event predates its proxy.
 */
const m = (comet, baseToken, startBlock) => Object.freeze({ comet, baseToken, startBlock });
export const COMPOUND_V3_DEPLOYMENTS = Object.freeze({
  1: Object.freeze({
    blockTimeMs: 12_000n,
    markets: Object.freeze({
      usdc: m("0xc3d688b66703497daa19211eedff47f25384cdc3", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", 15_331_586n),
      weth: m("0xa17581a9e3356d9a858b789d68b4d866e593ae94", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", 16_400_710n),
      usdt: m("0x3afdc9bca9213a35503b077a6072f3d0d5ab0840", "0xdac17f958d2ee523a2206206994597c13d831ec7", 20_190_637n),
      wsteth: m("0x3d0bb1ccab520a66e607822fc55bc921738fafe3", "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0", 20_683_535n),
      usds: m("0x5d409e56d886231adaf00c8775665ad0f9897b56", "0xdc035d45d973e3ec169d2276ddab16f1e407384f", 20_987_551n),
      wbtc: m("0xe85dc543813b8c2cfeaac371517b925a166a9293", "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599", 21_820_087n),
    }),
  }),
  8453: Object.freeze({
    blockTimeMs: 2_000n,
    markets: Object.freeze({
      usdbc: m("0x9c4ec768c28520b50860ea7a15bd7213a9ff58bf", "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca", 2_197_588n),
      weth: m("0x46e6b214b524310239732d51387075e0e70970bf", "0x4200000000000000000000000000000000000006", 2_495_303n),
      usdc: m("0xb125e6687d4313864e53df431d5425969c15eb2f", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 11_699_480n),
      aero: m("0x784efeb622244d2348d4f2522f8860b96fbece89", "0x940181a94a35a4569e4529a3cdfb74e38fd98631", 20_852_405n),
      usds: m("0x2c776041ccfe903071af44aa147368a9c8eea518", "0x820c137fa70c8691f0e44dc420a5e53c168921dc", 26_046_502n),
    }),
  }),
  42161: Object.freeze({
    blockTimeMs: 250n,
    markets: Object.freeze({
      "usdc.e": m("0xa5edbdd9646f8dff606d7448e414884c7d905dca", "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8", 87_335_214n),
      usdc: m("0x9c4ec768c28520b50860ea7a15bd7213a9ff58bf", "0xaf88d065e77c8cc2239327c5edb3a432268e5831", 122_080_500n),
      weth: m("0x6f7d514bbd4aff3bcd1140b7344b32f063dee486", "0x82af49447d8a07e3bd95bd0d56f35241523fbab1", 219_386_101n),
      usdt: m("0xd98be00b5d27fc98112bde293e487f8d4ca57d07", "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9", 223_796_350n),
    }),
  }),
});

export const COMET_TOPICS = Object.freeze({
  Withdraw: eventTopic("Withdraw(address,address,uint256)"),
  Supply: eventTopic("Supply(address,address,uint256)"),
  AbsorbDebt: eventTopic("AbsorbDebt(address,address,uint256,uint256)"),
});
export const FN = Object.freeze({
  isLiquidatable: defineFn("isLiquidatable(address)", ["address"], ["bool"]),
  borrowBalanceOf: defineFn("borrowBalanceOf(address)", ["address"], ["uint256"]),
  baseToken: defineFn("baseToken()", [], ["address"]),
  baseTokenPriceFeed: defineFn("baseTokenPriceFeed()", [], ["address"]),
  numAssets: defineFn("numAssets()", [], ["uint8"]),
  // CometCore.AssetInfo is all-static: offset, asset, priceFeed, scale, borrowCF, liquidateCF, liquidationFactor, supplyCap
  getAssetInfo: defineFn("getAssetInfo(uint8)", ["uint8"], ["uint8", "address", "address", "uint64", "uint64", "uint64", "uint64", "uint128"]),
  userCollateral: defineFn("userCollateral(address,address)", ["address", "address"], ["uint128", "uint128"]),
  // R9 cross-check (CometStorage.sol:11-34, :69; CometExt.sol:52-62; CWEAL:72, :344-348)
  baseScale: defineFn("baseScale()", [], ["uint256"]),
  totalsBasic: defineFn("totalsBasic()", [], ["uint64", "uint64", "uint64", "uint64", "uint104", "uint104", "uint40", "uint8"]),
  userBasic: defineFn("userBasic(address)", ["address"], ["int104", "uint64", "uint64", "uint16", "uint8"]),
  getPrice: defineFn("getPrice(address)", ["address"], ["uint256"]),
});
/** Comet's own scales (CometCore.sol:51, :57). */
export const BASE_INDEX_SCALE = 10n ** 15n;
export const FACTOR_SCALE = 10n ** 18n;

/** R7: the closed list of codes an account's `refused` bucket may carry, and the `dead` bucket's. */
export const ACCOUNT_REFUSAL_CODES = Object.freeze([
  "COMET_WIRING_CHANGED", "ASSET_LIST_UNREADABLE", "ACCOUNTING_UNREADABLE", "ROW_UNREADABLE", "LIQUIDATABLE_WITHOUT_DEBT",
  "OVER_CANDIDATE_CAP", "PRICE_UNREADABLE", "COLLATERAL_UNREADABLE", "ACCOUNTING_MISMATCH",
]);
export const DEAD_CODES = Object.freeze(["NO_COLLATERAL"]);
/** R7 / R8: the closed list of chain statuses (anything else is reported as SCAN_ERROR). */
export const SCAN_STATUS_CODES = Object.freeze(new Set([
  "OK", "DEGRADED", "BACKFILL_IN_PROGRESS", "SCAN_ERROR", "INDEX_ERROR",
  "RPC_PROVIDERS_INSUFFICIENT", "RPC_NO_ENDPOINTS", "RPC_URL_INVALID", "RPC_WRONG_CHAIN",
  "INDEX_AHEAD_OF_HEAD", "RECONCILING_INDEX", "CURSOR_UNANCHORED", "REORG_BELOW_CURSOR", "CURSOR_UNCONFIRMED", "CURSOR_ANSWER_MISMATCH",
  "SCAN_QUORUM_UNMET", "SCAN_PIN_STALE", "STALE_HEAD", "FUTURE_HEAD", "RPC_MALFORMED", "RPC_RATE_LIMITED", "RPC_ALL_ENDPOINTS_FAILED",
  "SCAN_BLOCK_NOT_CANONICAL", "SCAN_HEADER_MISMATCH", "SCAN_HEADER_UNATTESTED", "BASE_FEE_MISMATCH", "BASE_FEE_UNATTESTED",
  "MULTICALL_LENGTH_MISMATCH", "SCAN_STATE_MISMATCH",
  "INDEX_CORRUPT", "INDEX_UNREADABLE", "INDEX_SYMLINK_REFUSED", "INDEX_CHAIN_MISMATCH", "INDEX_MORPHO_MISMATCH",
]));
/** R8: an error's closed-list code (never its message: provider text stays in the process). */
const codeOf = (e, fallback) => (typeof e?.code === "string" && SCAN_STATUS_CODES.has(e.code) ? e.code : fallback);
/** R8: the index run codes the status may carry (the shared indexer's own statuses; anything else INDEX_ERROR). */
const INDEX_RUN_CODES = new Set([
  "OK", "HEAD_BEFORE_START", "HEAD_BEHIND_INDEX", "RANGE_LIMIT_AT_FLOOR", "DISCOVERY_BEHIND", "RPC_MALFORMED", "RPC_ERROR", "INDEX_ERROR",
  "INDEX_CORRUPT", "INDEX_UNREADABLE", "INDEX_SYMLINK_REFUSED", "INDEX_CHAIN_MISMATCH", "INDEX_MORPHO_MISMATCH", "INVALID_INPUT",
]);
const indexCode = (x) => (typeof x === "string" && INDEX_RUN_CODES.has(x) ? x : "INDEX_ERROR");

/** R2 distinctness: a provider client's identity, the repo's rpcProviderKey rule on its `provider` tag (blank: none). */
export function providerIdentityOf(p) {
  const s = typeof p?.provider === "string" ? p.provider.trim().toLowerCase() : "";
  if (!s) return null;
  return rpcProviderKey(s) ?? rpcProviderKey(`https://${s}`) ?? s;
}
const distinctIdentities = (ps) => new Set((ps ?? []).map(providerIdentityOf).filter((x) => x !== null)).size;
/** One index entry per Comet (every account): the event names no market. */
export const ALL_ACCOUNTS_MARKET = `0x${"00".repeat(32)}`;
export const COMET_EVENT = Object.freeze({
  byMarket: false,
  shapes: Object.freeze([
    Object.freeze({ topic0: COMET_TOPICS.Withdraw, topicCount: 3, borrowerTopic: 1 }),
    Object.freeze({ topic0: COMET_TOPICS.Supply, topicCount: 3, borrowerTopic: 2 }),
    Object.freeze({ topic0: COMET_TOPICS.AbsorbDebt, topicCount: 3, borrowerTopic: 2 }),
  ]),
  positionFn: FN.borrowBalanceOf, positionArgs: (_id, a) => [a], debtOf: (v) => v[0],
});
export const MAX_COMET_ASSETS = 24;
export const MAX_SCAN_CONCURRENCY = 64;
export const MAX_CANDIDATES = 64;
export const MAX_HEAD_LAG_S = 30;
export const INDEX_EVERY_MS = 60_000;
export const MAX_BORROWERS_PER_COMET = 100_000;
/** r2: the Aave scan's per-reply byte cap and client (shared, not copied). A health chunk is ~150 rows; 2 MiB holds
 * ~6,000 Comet logs, far above a 500-block (indexer floor) range of one Comet on every listed chain. */
export const COMPOUND_V3_MAX_RPC_RESPONSE_BYTES = AAVE_V3_MAX_RPC_RESPONSE_BYTES;
export const compoundV3Rpc = aaveV3Rpc;

export function compoundV3Deployment(chainId) {
  const d = COMPOUND_V3_DEPLOYMENTS[chainId];
  if (!d) throw new SafetyError("CHAIN_UNSUPPORTED", `no verified Comet for chain ${String(chainId).slice(0, 12)}`);
  return d;
}

/**
 * R9: Comet.isLiquidatable recomputed exactly (CWEAL:418-453 with CometCore.sol:79-99 and CWEAL:554-598), BigInt division
 * truncating toward zero as Solidity's does. `prices[i]` is null when that asset's pinned getPrice was refused; a price
 * the chain would need (the base, then each asset in assetsIn reached while liquidity < 0) being null is
 * { liquidatable: null, missingPrice: true }: never a guess, never a fallback.
 * -> { liquidatable: boolean | null, liquidity: bigint | null, missingPrice: boolean }
 */
export function cometLiquidity({ principal, assetsIn, reserved, baseBorrowIndex, basePrice, baseScale, assets, balances, prices }) {
  if (principal >= 0n) return { liquidatable: false, liquidity: null, missingPrice: false };
  if (basePrice === null) return { liquidatable: null, liquidity: null, missingPrice: true };
  const presentValue = -((-principal * baseBorrowIndex) / BASE_INDEX_SCALE); // -presentValueBorrow(baseBorrowIndex, -principal)
  let liquidity = (presentValue * basePrice) / baseScale; // signedMulPrice
  for (let i = 0; i < assets.length; i++) {
    const inAsset = i < 16 ? ((assetsIn >> BigInt(i)) & 1n) === 1n : i < 24 ? ((reserved >> BigInt(i - 16)) & 1n) === 1n : false;
    if (!inAsset) continue;
    if (liquidity >= 0n) return { liquidatable: false, liquidity, missingPrice: false };
    if (prices[i] === null) return { liquidatable: null, liquidity: null, missingPrice: true };
    const newAmount = (balances[i] * prices[i]) / assets[i].scale; // mulPrice
    liquidity += (newAmount * assets[i].liquidateCollateralFactor) / FACTOR_SCALE; // mulFactor
  }
  return { liquidatable: liquidity < 0n, liquidity, missingPrice: false };
}

/** R7: the per-Comet bucket counts derived from its ledger (Map account -> { bucket, code }). */
function countsOf(ledger) {
  const c = { scanned: ledger.size, healthy: 0, flagged: 0, live: 0, dead: 0, refused: 0, refusedBy: {}, deadBy: {} };
  for (const { bucket, code } of ledger.values()) {
    c[bucket] += 1;
    if (bucket !== "healthy") c.flagged += 1;
    if (bucket === "refused") c.refusedBy[code] = (c.refusedBy[code] ?? 0) + 1;
    if (bucket === "dead") c.deadBy[code] = (c.deadBy[code] ?? 0) + 1;
  }
  return c;
}

const COMET_HEADER_ROWS = 3 + MAX_COMET_ASSETS + 2; // baseToken, baseTokenPriceFeed, numAssets, getAssetInfo x 24, baseScale, totalsBasic
const healthItems = (mk, who) => [
  { target: mk.comet, fn: FN.baseToken }, { target: mk.comet, fn: FN.baseTokenPriceFeed }, { target: mk.comet, fn: FN.numAssets },
  ...Array.from({ length: MAX_COMET_ASSETS }, (_, i) => ({ target: mk.comet, fn: FN.getAssetInfo, args: [BigInt(i)] })),
  { target: mk.comet, fn: FN.baseScale }, { target: mk.comet, fn: FN.totalsBasic },
  ...who.flatMap((a) => [{ target: mk.comet, fn: FN.isLiquidatable, args: [a] }, { target: mk.comet, fn: FN.borrowBalanceOf, args: [a] }]),
];

/** Health rows of one Comet -> its context and ledger (healthy / refused decided here; `pending` = to cross-check). */
function classifyComet(mk, who, rows) {
  const [base, feed, num] = rows;
  const infos = rows.slice(3, 3 + MAX_COMET_ASSETS);
  const [scaleRow, totalsRow] = rows.slice(3 + MAX_COMET_ASSETS, COMET_HEADER_ROWS);
  const health = rows.slice(COMET_HEADER_ROWS);
  const ledger = new Map();
  const pending = [];
  const n = num.ok ? Number(num.value[0]) : -1;
  const assets = n >= 0 && n <= MAX_COMET_ASSETS && infos.slice(0, n).every((r) => r.ok)
    ? infos.slice(0, n).map((r) => ({ offset: r.value[0], asset: r.value[1], priceFeed: r.value[2], scale: r.value[3], liquidateCollateralFactor: r.value[5], liquidationFactor: r.value[6] }))
    : null;
  let cometCode = null;
  if (!base.ok || base.value[0] !== mk.baseToken) cometCode = "COMET_WIRING_CHANGED";
  else if (!assets || !feed.ok || assets.some((a, i) => a.offset !== BigInt(i) || a.scale === 0n)) cometCode = "ASSET_LIST_UNREADABLE";
  else if (!scaleRow.ok || scaleRow.value[0] === 0n || !totalsRow.ok || totalsRow.value[1] === 0n) cometCode = "ACCOUNTING_UNREADABLE";
  for (let i = 0; i < who.length; i++) {
    if (ledger.has(who[i])) continue; // (the index never lists an account twice; a repeat is the same account)
    if (cometCode) {
      ledger.set(who[i], { bucket: "refused", code: cometCode });
      continue;
    }
    const [liq, debt] = [health[2 * i], health[2 * i + 1]];
    if (!liq.ok || !debt.ok) ledger.set(who[i], { bucket: "refused", code: "ROW_UNREADABLE" });
    else if (liq.value[0] !== true) ledger.set(who[i], { bucket: "healthy", code: null });
    else if (debt.value[0] === 0n) ledger.set(who[i], { bucket: "refused", code: "LIQUIDATABLE_WITHOUT_DEBT" });
    else {
      ledger.set(who[i], { bucket: "refused", code: "OVER_CANDIDATE_CAP" }); // until selected for the cross-check below
      pending.push({ borrower: who[i], borrowBalance: debt.value[0] });
    }
  }
  return {
    mk, cometCode, ledger, pending, assets,
    baseFeed: cometCode ? null : feed.value[0],
    baseScale: cometCode ? null : scaleRow.value[0],
    baseBorrowIndex: cometCode ? null : totalsRow.value[1],
  };
}

/** R9: one selected account's verify rows -> its bucket (and its seizable collateral when live). */
function verifyAccount(cx, p, basePrice, assetPrices, ub, coll) {
  if (!ub.ok || coll.some((r) => !r.ok)) return { bucket: "refused", code: !ub.ok ? "ACCOUNTING_UNREADABLE" : "COLLATERAL_UNREADABLE" };
  const [principal, , , assetsIn, reserved] = ub.value;
  const balances = coll.map((r) => r.value[0]);
  const v = cometLiquidity({ principal, assetsIn, reserved, baseBorrowIndex: cx.baseBorrowIndex, basePrice, baseScale: cx.baseScale, assets: cx.assets, balances, prices: assetPrices });
  if (v.missingPrice) return { bucket: "refused", code: "PRICE_UNREADABLE" };
  // the chain said liquidatable: the protocol's own accounting at the same pin must say so too, and the accrued debt
  // (borrowBalanceOf) can never be below the present value at the stored index
  const storedDebt = principal < 0n ? (-principal * cx.baseBorrowIndex) / BASE_INDEX_SCALE : 0n;
  if (v.liquidatable !== true || p.borrowBalance < storedDebt) return { bucket: "refused", code: "ACCOUNTING_MISMATCH" };
  const inAsset = (i) => (i < 16 ? ((assetsIn >> BigInt(i)) & 1n) === 1n : ((reserved >> BigInt(i - 16)) & 1n) === 1n);
  const collateral = cx.assets.map((x, i) => ({ asset: x.asset, balance: balances[i], i })).filter((x) => inAsset(x.i) && x.balance > 0n).map(({ asset, balance }) => ({ asset, balance }));
  return collateral.length ? { bucket: "live", code: null, collateral } : { bucket: "dead", code: "NO_COLLATERAL" };
}

/**
 * Health of every indexed borrower of `markets` ([{ name, comet, baseToken }]) through `quorum` (an openScanQuorum of
 * this chain): one pinned callMany, then (only when some account is flagged liquidatable) ONE more for the R9
 * cross-check of the selected accounts (userBasic, userCollateral of every asset, getPrice of the base and every asset).
 * Both batches strictAnswers (R2). Throws the quorum's code on any disagreement or unattested batch.
 * Selection: each Comet's largest borrowBalance first (address on ties), round-robin over the Comets in deployment
 * order (base units of two Comets are never compared), at most MAX_CANDIDATES per chain; the rest are refused
 * OVER_CANDIDATE_CAP. Every account lands in exactly one bucket of its Comet's ledger (R7, non-enumerable `ledger`).
 */
export async function scanCompoundV3Health({ quorum, markets, borrowers }) {
  const strict = { mismatchCode: "SCAN_STATE_MISMATCH", strictAnswers: true };
  const whoOf = (mk) => [...new Set(borrowers.get(mk.comet) ?? [])];
  const groups = markets.map((mk) => ({ mk, who: whoOf(mk) }));
  const items = groups.flatMap(({ mk, who }) => healthItems(mk, who));
  const rows = await quorum.callMany(items, strict);
  if (rows.length !== items.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", "health rows do not match the request");
  let k = 0;
  const comets = groups.map(({ mk, who }) => {
    const span = COMET_HEADER_ROWS + 2 * who.length;
    const cx = classifyComet(mk, who, rows.slice(k, k + span));
    k += span;
    return cx;
  });
  // selection for the cross-check (the rest stay OVER_CANDIDATE_CAP)
  const per = comets.map((cx) => cx.pending.slice().sort((a, b) => (a.borrowBalance !== b.borrowBalance ? (a.borrowBalance > b.borrowBalance ? -1 : 1) : a.borrower < b.borrower ? -1 : 1)));
  const total = per.reduce((s, l) => s + l.length, 0);
  const selected = [];
  for (let r = 0; selected.length < Math.min(total, MAX_CANDIDATES); r++) {
    per.forEach((list, ci) => {
      if (list[r] && selected.length < MAX_CANDIDATES) selected.push({ ci, p: list[r] });
    });
  }
  let collateralRounds = 0;
  const candidates = [];
  if (selected.length) {
    const priceComets = [...new Set(selected.map((s) => s.ci))];
    const req = [
      ...priceComets.flatMap((ci) => [comets[ci].baseFeed, ...comets[ci].assets.map((x) => x.priceFeed)].map((f) => ({ target: comets[ci].mk.comet, fn: FN.getPrice, args: [f] }))),
      ...selected.flatMap(({ ci, p }) => [
        { target: comets[ci].mk.comet, fn: FN.userBasic, args: [p.borrower] },
        ...comets[ci].assets.map((x) => ({ target: comets[ci].mk.comet, fn: FN.userCollateral, args: [p.borrower, x.asset] })),
      ]),
    ];
    const got = await quorum.callMany(req, strict);
    if (got.length !== req.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", "verify rows do not match the request");
    collateralRounds = 1;
    let j = 0;
    const prices = new Map();
    for (const ci of priceComets) {
      const span = 1 + comets[ci].assets.length;
      const r = got.slice(j, j + span).map((x) => (x.ok && x.value[0] > 0n ? x.value[0] : null)); // R9: a refused price is null, never a stand-in
      prices.set(ci, { base: r[0], assets: r.slice(1) });
      j += span;
    }
    for (const { ci, p } of selected) {
      const cx = comets[ci];
      const ub = got[j];
      const coll = got.slice(j + 1, j + 1 + cx.assets.length);
      j += 1 + cx.assets.length;
      const pr = prices.get(ci);
      const v = verifyAccount(cx, p, pr.base, pr.assets, ub, coll);
      cx.ledger.set(p.borrower, { bucket: v.bucket, code: v.code });
      if (v.bucket === "live") {
        const c = { market: cx.mk.name, comet: cx.mk.comet, baseToken: cx.mk.baseToken, borrower: p.borrower, borrowBalance: p.borrowBalance, collateralReadable: true, collateral: v.collateral };
        // asset infos and the base price feed stay with the candidate for the execution planner, out of keeper_status.json
        candidates.push(Object.defineProperties(c, { assets: { value: cx.assets }, baseFeed: { value: cx.baseFeed } }));
      }
    }
  }
  const status = comets.map((cx) => {
    const c = countsOf(cx.ledger);
    const st = { market: cx.mk.name, comet: cx.mk.comet, status: cx.cometCode ?? (c.refused > 0 ? "DEGRADED" : "OK"), ...c };
    return Object.defineProperty(st, "ledger", { value: cx.ledger }); // R7: per-account buckets (tests; never serialised)
  });
  const sum = (key) => status.reduce((s, x) => s + x[key], 0);
  return {
    block: quorum.head.number, blockHash: quorum.head.hash, markets: status,
    scanned: sum("scanned"), flagged: sum("flagged"), live: sum("live"), dead: sum("dead"), refused: sum("refused"),
    liquidatableCount: sum("live"), collateralRounds, candidates,
  };
}

const flag01 = (env, k) => {
  const v = String(env[k] ?? "0").trim();
  if (v !== "0" && v !== "1") throw new RangeError(`${k} must be "0" or "1"`);
  return v === "1";
};
const intEnv = (env, k, dflt, min, max) => {
  const raw = String(env[k] ?? "").trim();
  if (raw === "") return dflt;
  const v = /^\d{1,12}$/.test(raw) ? Number(raw) : NaN;
  if (!(v >= min && v <= max)) throw new RangeError(`${k} must be an integer in [${min}, ${max}]`);
  return v;
};

/**
 * Env -> config, or null when KEEPER_COMPOUND_V3_DISCOVERY is not "1" (default 0: nothing is built or read). Each chain
 * in KEEPER_COMPOUND_V3_CHAINS (default 1,8453,42161) reads KEEPER_COMPOUND_V3_RPC_URLS_<chainId>, else the Aave scan's
 * KEEPER_AAVE_V3_RPC_URLS_<chainId>, which should name >= 2 distinct providers (registrable domains). r2: a chain
 * without them (or with a URL its client refuses) is refused alone: its entry carries `refused`
 * (RPC_PROVIDERS_INSUFFICIENT, or the client's code) and no rpc, and reports that status every cycle with no I/O, while
 * the other chains scan. A malformed flag, chain list, start block or chunk count is still a RangeError (main exits 2
 * before any I/O): those are typos in static config, not one chain's providers. KEEPER_COMPOUND_V3_START_BLOCK_<chainId>
 * only moves each Comet's backfill start LATER (max(creation block, value): older borrowers are then missed, by the
 * operator's choice).
 */
export function compoundV3DiscoveryConfig(env = {}, { stateDir, rpcFactory = compoundV3Rpc } = {}) {
  if (!flag01(env, "KEEPER_COMPOUND_V3_DISCOVERY")) return null;
  const ids = String(env.KEEPER_COMPOUND_V3_CHAINS ?? "1,8453,42161").split(",").map((s) => s.trim()).filter(Boolean);
  if (!ids.length || new Set(ids).size !== ids.length) throw new RangeError("KEEPER_COMPOUND_V3_CHAINS must list distinct chain ids");
  const chains = ids.map((id) => {
    const chainId = Number(id);
    const d = COMPOUND_V3_DEPLOYMENTS[chainId];
    if (!/^\d+$/.test(id) || !d) throw new RangeError(`KEEPER_COMPOUND_V3_CHAINS: no verified Comet for chain ${id.slice(0, 12)}`);
    const sb = String(env[`KEEPER_COMPOUND_V3_START_BLOCK_${chainId}`] ?? "").trim();
    if (sb !== "" && !/^\d{1,12}$/.test(sb)) throw new RangeError(`KEEPER_COMPOUND_V3_START_BLOCK_${chainId} must be a block number`);
    const floor = sb === "" ? 0n : BigInt(sb);
    const markets = Object.entries(d.markets).map(([name, mk]) => ({
      name, ...mk, startBlock: mk.startBlock > floor ? mk.startBlock : floor,
      file: path.join(stateDir, `compound_v3_borrowers_${chainId}_${mk.comet}.json`),
    }));
    const base = { chainId, blockTimeMs: d.blockTimeMs, markets };
    const raw = String(env[`KEEPER_COMPOUND_V3_RPC_URLS_${chainId}`] ?? "").trim() || String(env[`KEEPER_AAVE_V3_RPC_URLS_${chainId}`] ?? "").trim();
    const urls = raw.split(",").map((s) => s.trim()).filter(Boolean);
    let rpc = null;
    try {
      rpc = urls.length ? rpcFactory(urls, chainId) : null;
    } catch (e) {
      return { ...base, rpc: null, refused: { status: codeOf(e, "RPC_PROVIDERS_INSUFFICIENT"), error: `KEEPER_COMPOUND_V3_RPC_URLS_${chainId}: the RPC client refused the configured URLs` } };
    }
    // R2: >= 2 DISTINCT provider identities (rpcProviderKey), not merely two client objects
    if (!rpc || !Array.isArray(rpc.providers) || distinctIdentities(rpc.providers) < 2) {
      const n = Array.isArray(rpc?.providers) ? distinctIdentities(rpc.providers) : 0;
      return {
        ...base, rpc: null,
        refused: { status: "RPC_PROVIDERS_INSUFFICIENT", error: `KEEPER_COMPOUND_V3_RPC_URLS_${chainId} (or KEEPER_AAVE_V3_RPC_URLS_${chainId}) must name >= 2 distinct providers (${n} configured)` },
      };
    }
    return { ...base, rpc, refused: null };
  });
  return { chains, indexEveryMs: INDEX_EVERY_MS, chunksPerRun: intEnv(env, "KEEPER_COMPOUND_V3_INDEX_CHUNKS_PER_RUN", 32, 1, 100_000) };
}

/**
 * R1 + R2: are the index anchors (each { block, hash }) blocks of the pinned chain? Per scan provider, in parallel: one
 * eth_getBlockByNumber per anchor, then quorum.confirmPin(p) AFTER every reply landed; a provider's replies count only
 * when that confirmation succeeds (else PIN_UNCONFIRMED: no answer). Each reply is classified by the shared
 * classifyProviderOutcome (#842), never by a rule of this module: a NO_ANSWER provider is absent; an ANSWER that is a
 * JSON-RPC error, or a result that is not a block object of that number with a 32-byte hash (type-checked before any
 * pattern, R8), refuses the check (CURSOR_ANSWER_MISMATCH). A confirmed hash other than the anchor's -> false (the
 * block left the canonical chain); fewer than 2 DISTINCT confirmed providers naming it -> CURSOR_UNCONFIRMED.
 * -> the anchors that are NOT on the pinned chain ([] when all are).
 */
export async function anchorsOnPinnedChain(quorum, anchors) {
  if (!anchors.length) return [];
  const per = await Promise.all((quorum.scanProviders ?? []).map(async (p) => {
    const replies = await Promise.all(anchors.map((k) => Promise.resolve()
      .then(() => p.call("eth_getBlockByNumber", [toQuantity(k.block), false]))
      .then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }))));
    const pinConfirmed = await Promise.resolve().then(() => quorum.confirmPin(p)).then(() => true, () => false);
    return { id: providerIdentityOf(p), got: replies.map((o) => classifyProviderOutcome({ ...o, pinConfirmed })) };
  }));
  const gone = [];
  anchors.forEach((k, i) => {
    const hashes = [];
    for (const { id, got } of per) {
      const c = got[i];
      if (c.kind === "NO_ANSWER") continue;
      const b = c.error ? null : c.value;
      const hash = b && typeof b === "object" && !Array.isArray(b) && typeof b.hash === "string" && /^0x[0-9a-fA-F]{64}$/.test(b.hash) ? b.hash.toLowerCase() : null;
      let num = null;
      try {
        num = b && typeof b.number === "string" ? quantityToBig(b.number, "block.number") : null;
      } catch {
        num = null;
      }
      if (hash === null || num !== k.block) throw new SafetyError("CURSOR_ANSWER_MISMATCH", `a confirmed provider answered the anchor block ${k.block} read with an error or a malformed block`);
      hashes.push({ id, hash });
    }
    if (hashes.some((h) => h.hash !== k.hash)) {
      gone.push(k);
      return;
    }
    const n = new Set(hashes.map((h) => h.id).filter((x) => x !== null)).size;
    if (n < 2) throw new SafetyError("CURSOR_UNCONFIRMED", `${n} distinct confirmed provider(s) named the anchor block ${k.block}, 2 required`);
  });
  return gone;
}

/**
 * The runner's per-cycle source: ({ nowMs }) -> { schema, liveBroadcastCapable: false, chains: [...] }. Never throws
 * (R8: one chain's trouble is that chain's closed-list code and no candidates; anything unexpected is SCAN_ERROR);
 * chains run in parallel. `exec` (PR 2, compound_v3_liquidation_exec.mjs) plans the live candidates on the same quorum
 * and pin, only after every CURSOR check passed: `candidate.execution` (closed-form records, R4).
 */
export function createCompoundV3DiscoverySource(cfg, { clock = () => performance.now(), exec = null } = {}) {
  // r3 (#830 r3's fix, per Comet): no reorg state in memory (each Comet's anchor and reconciling flag live in its index
  // file); `reconcileNext` only queues a reconciling run for evidence seen while another run was in flight (r4: that
  // evidence is already on disk)
  const st = new Map(cfg.chains.map((c) => [c.chainId, { running: null, lastStartMs: null, last: null, reconcileNext: null }]));
  const kickIndex = (c, q, nowMs, now = false, reconcile = false) => {
    const s = st.get(c.chainId);
    if (s.running) {
      if (reconcile) s.reconcileNext = { q, nowMs };
      return;
    }
    if (!now && s.lastStartMs !== null && nowMs - s.lastStartMs < cfg.indexEveryMs) return;
    s.lastStartMs = nowMs;
    const evidenceSeq = reorgEvidenceSeqNow(); // r4: one sequence for the whole pass (every Comet's run, in turn)
    // R2: the index's pinned batches (its zero-debt prune) are strict too: one provider's error answer refuses them
    const callMany = (items, o = {}) => q.callMany(items, { mismatchCode: "SCAN_STATE_MISMATCH", ...o, strictAnswers: true });
    s.running = (async () => {
      const last = {};
      for (const mk of c.markets) { // one Comet after another: a chain's index never holds more than one log range in flight
        try {
          // reorg evidence is about the chain, not one Comet: a reconciling run flags (and re-reads) every indexed Comet
          const r = await runBorrowerIndexer({
            rpc: c.rpc, file: mk.file, chainId: c.chainId, morpho: mk.comet, event: COMET_EVENT,
            markets: [{ marketId: ALL_ACCOUNTS_MARKET, startBlock: mk.startBlock }],
            quorum: { providers: q.scanProviders, callMany, confirmPin: q.confirmPin, head: q.head.number, headHash: q.head.hash },
            reorgLookbackBlocks: reorgLookbackBlocksFor(c.blockTimeMs), maxChunksPerMarket: cfg.chunksPerRun,
            maxBorrowersPerMarket: MAX_BORROWERS_PER_COMET, pruneZeroBorrowShares: true, rewindBelowCursor: true, reconcile, evidenceSeq,
          });
          const x = r.markets[ALL_ACCOUNTS_MARKET];
          // R8: the run's code only (its free-text error can carry provider text)
          last[mk.name] = {
            status: indexCode(x.status), lastIndexedBlock: x.lastIndexedBlock, complete: x.complete === true, borrowers: x.borrowers, newBorrowers: x.newBorrowers, pruned: x.pruned,
            reconciling: x.reconciling === true, ...(x.rewoundFrom !== undefined ? { rewoundFrom: x.rewoundFrom } : {}),
          };
        } catch (e) {
          last[mk.name] = { status: indexCode(e?.code), complete: false };
        }
      }
      s.last = last;
    })().catch(() => {}).finally(() => {
      s.running = null;
      const next = s.reconcileNext;
      s.reconcileNext = null;
      if (next) kickIndex(c, next.q, next.nowMs, true, true); // persist the evidence now, not on the next cycle
    });
  };
  /**
   * R7 coverage: a Comet's log coverage is complete through the pin only when its durable cursor (every agreed range
   * from its start block on, contiguous) is within two index intervals of the pin (the background cadence): a backfill
   * cut short by its chunk budget, or no index yet, is incomplete (BACKFILL_IN_PROGRESS); this process's last index run
   * of that Comet having failed is a failure (DEGRADED).
   */
  const coverageOf = (c, s, stored, head) => {
    const maxLagBlocks = BigInt(Math.max(1, Math.ceil((2 * cfg.indexEveryMs) / Number(c.blockTimeMs))));
    const incompleteComets = [];
    const failedComets = [];
    for (const { mk, cursor } of stored) {
      const run = s.last?.[mk.name] ?? null;
      if (run && run.status !== "OK") failedComets.push(mk.name);
      else if (cursor === null || head - cursor > maxLagBlocks) incompleteComets.push(mk.name);
    }
    return { complete: incompleteComets.length === 0 && failedComets.length === 0, incompleteComets, failedComets, maxLagBlocks };
  };
  const scanChain = async (c, nowMs) => {
    const s = c.refused ? null : st.get(c.chainId);
    const out = { chainId: c.chainId, status: "OK", error: null, candidates: [], index: s?.last ?? null, indexRunning: s ? s.running !== null : false };
    if (c.refused) return { ...out, ...c.refused }; // r2: this chain alone, no I/O
    const borrowers = new Map();
    const stored = []; // [{ mk, cursor, anchor, reconciling }]: each Comet's durable cursor and r3 anchor / flag
    try {
      for (const mk of c.markets) {
        const index = loadBorrowerIndex(mk.file, { chainId: c.chainId, morpho: mk.comet });
        borrowers.set(mk.comet, borrowersForMarket(index, ALL_ACCOUNTS_MARKET));
        const m = index.markets.get(ALL_ACCOUNTS_MARKET) ?? null;
        stored.push({ mk, cursor: m?.lastIndexedBlock ?? null, anchor: m?.anchor ?? null, reconciling: m?.reconciling === true });
      }
    } catch (e) {
      return { ...out, status: codeOf(e, "INDEX_ERROR"), error: "a Comet index file could not be loaded" };
    }
    try {
      const t0 = clock();
      const q = await openScanQuorum(c.rpc, { chainId: c.chainId, nowMs, maxHeadLagS: MAX_HEAD_LAG_S, concurrency: MAX_SCAN_CONCURRENCY });
      const t1 = clock();
      const pinned = { block: q.head.number, blockHash: q.head.hash };
      // r3: the Aave scan's refusals (#830 r3), in its order, over every Comet of the chain. Each is reorg evidence (or
      // unknown ancestry): no candidates on the chain, and a reconciling index run starts at once (not on the interval),
      // which first persists `reconciling` into each indexed Comet's file. r4: the evidence is persisted HERE, into
      // every Comet's file, synchronously, before this scan returns (an in-flight pass would only queue the
      // reconciling one, and a restart would lose the queue); RECONCILING_INDEX passes persist = false (already on
      // disk, and re-recording it would void the pass under way)
      const refuse = (status, error, persist = true) => {
        const failed = [];
        if (persist) {
          for (const { mk } of stored) {
            try {
              markReorgEvidence(mk.file, { chainId: c.chainId, morpho: mk.comet, marketId: ALL_ACCOUNTS_MARKET });
            } catch {
              failed.push(mk.name);
            }
          }
        }
        kickIndex(c, q, nowMs, true, true);
        return { ...out, ...pinned, status, error: failed.length ? `${error}; evidence not persisted (${failed.join(", ")})` : error };
      };
      const head = q.head.number;
      const ahead = stored.find((x) => x.cursor !== null && head < x.cursor);
      if (ahead) return refuse("INDEX_AHEAD_OF_HEAD", `the agreed pin ${head} is below the ${ahead.mk.name} Comet's index cursor ${ahead.cursor}`);
      const pending = stored.find((x) => x.reconciling);
      if (pending) return refuse("RECONCILING_INDEX", `reorg evidence at the ${pending.mk.name} Comet's index cursor ${pending.cursor}: no candidates until an agreed re-read lands`, false);
      const loose = stored.find((x) => x.cursor !== null && x.anchor === null);
      if (loose) return refuse("CURSOR_UNANCHORED", `the ${loose.mk.name} Comet's index cursor ${loose.cursor} has no anchor hash: its ancestry is unproven`);
      const forked = stored.find((x) => x.anchor && head === x.anchor.block && q.head.hash !== x.anchor.hash);
      if (forked) return refuse("REORG_BELOW_CURSOR", `block ${forked.anchor.block} changed hash under the ${forked.mk.name} Comet's index anchor`);
      const behind = stored.find((x) => x.anchor && head < x.anchor.block);
      if (behind) return refuse("REORG_BELOW_CURSOR", `the agreed pin ${head} is below the ${behind.mk.name} Comet's index anchor ${behind.anchor.block}`);
      // the anchors behind the pin, one ancestry read per distinct { block, hash } (Comets indexed together share one)
      const past = [...new Map(stored.filter((x) => x.anchor && head > x.anchor.block).map(({ anchor: k }) => [`${k.block}:${k.hash}`, k])).values()];
      const [hs, oc] = await Promise.allSettled([
        scanCompoundV3Health({ quorum: q, markets: c.markets, borrowers }),
        anchorsOnPinnedChain(q, past), // R1 + R2
      ]);
      if (oc.status === "rejected") throw oc.reason; // CURSOR_UNCONFIRMED / CURSOR_ANSWER_MISMATCH: ancestry unproven, no run on this pin
      const gone = oc.value[0];
      if (gone) return refuse("REORG_BELOW_CURSOR", `block ${gone.block} is not an index anchor's block on the scan providers' chain`);
      kickIndex(c, q, nowMs); // r4: an ordinary run only on a pin whose ancestry holds every anchor (whatever the health batch did)
      if (hs.status === "rejected") throw hs.reason;
      const h = hs.value;
      // R7: OK only for a complete, wholly readable scan with complete log coverage through the pin
      const coverage = coverageOf(c, s, stored, head);
      const degraded = h.refused > 0 || h.markets.some((x) => x.status !== "OK") || coverage.failedComets.length > 0;
      const status = degraded ? "DEGRADED" : coverage.complete ? "OK" : "BACKFILL_IN_PROGRESS";
      const t2 = clock();
      // EXECUTE (PR 2): only live (cross-checked) candidates, on the same quorum and pin; a planner failure is that
      // chain's EXEC_ERROR on every candidate, never a scan failure
      let x = null;
      if (exec && h.candidates.length) {
        try {
          x = await exec({ quorum: q, chainId: c.chainId, candidates: h.candidates });
        } catch {
          x = { results: h.candidates.map(() => ({ status: "EXEC_ERROR" })) };
        }
        h.candidates.forEach((y, i) => (y.execution = x.results?.[i] ?? { status: "EXEC_ERROR" }));
      }
      return { ...out, ...h, status, coverage, providers: q.providers, timing: { headMs: t1 - t0, healthMs: t2 - t1, healthRounds: 1 + h.collateralRounds, ...(x?.timing ?? {}) } };
    } catch (e) {
      return { ...out, status: codeOf(e, "SCAN_ERROR"), error: null };
    }
  };
  const source = async ({ nowMs }) => {
    try {
      return {
        schema: COMPOUND_V3_SCAN_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        chains: await Promise.all(cfg.chains.map((c) => scanChain(c, nowMs).catch(() => ({ chainId: c.chainId, status: "SCAN_ERROR", error: null, candidates: [] })))),
      };
    } catch {
      return { schema: COMPOUND_V3_SCAN_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "SCAN_ERROR", chains: [] };
    }
  };
  source.indexing = async () => { // tests / shutdown: wait for the index (and any reconciling run queued behind it)
    while ([...st.values()].some((s) => s.running)) await Promise.all([...st.values()].map((s) => s.running));
  };
  return source;
}
