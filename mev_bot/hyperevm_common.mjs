/**
 * APEX MEV kit v2.2 — shared HyperEVM helpers: batched JSON-RPC with rate-limit retry and multi-endpoint failover,
 * Multicall3 batched reads, URL redaction for every log line, the verified address book, pool introspection (tokens,
 * decimals, factory round-trip, swap-callback name read from the pool's bytecode), artifact loading, revert decoding,
 * and Hyperliquid L1-action signing (for the one-time big-blocks toggle).
 * PR-M2: EIP-1167 minimal-proxy pools (the callback is read from the implementation's bytecode), word-level slot0 /
 * globalState decoding (7-word Uniswap V3 and 6-word Slipstream / Hybra V4 slot0 alike), the Hybra V4 and Upheaval
 * factories, KNTQ, 7 more pools (31), and the WOOFi PMM address book with its fail-closed startup check.
 * Pure Node built-ins + ethers. No keys are read here.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const KIT_DIR = __dirname;
export const ROOT = path.resolve(__dirname, "..");
export const ARTIFACT_PATH = path.join(__dirname, "artifacts", "ApexAtomicFlashExecutor.json");
export const CHAIN_ID = 999;
export const PUBLIC_RPC = "https://rpc.hyperliquid.xyz/evm";
export const HL_API = "https://api.hyperliquid.xyz";

// Verified on chain 2026-11-25 (token0/token1/fee/factory getPool round-trip; HyperLend provider.getPool()).
export const TOKENS = {
  WHYPE: { address: "0x5555555555555555555555555555555555555555", decimals: 18, hlCoin: "HYPE" },
  UBTC: { address: "0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463", decimals: 8, hlCoin: "BTC" },
  UETH: { address: "0xBe6727B535545C67d5cAa73dEa54865B92CF7907", decimals: 18, hlCoin: "ETH" },
  // USD₮0, verified 2026-11-25 as the asset of the Felix USDT0 Morpho vault; valued at its 1.00 USD peg
  USDT0: { address: "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb", decimals: 6, hlCoin: null, usdPeg: 1 },
  // Native USDC, verified 2026-11-26: symbol USDC, 6 decimals, a HyperLend reserve and the loan token of the largest
  // Morpho markets; valued at its 1.00 USD peg
  USDC: { address: "0xb88339CB7199b77E23DB6E890353E22632Ba630f", decimals: 6, hlCoin: null, usdPeg: 1 },
  // kHYPE (Kinetiq staked HYPE), verified 2026-11-26: symbol kHYPE, 18 decimals, a HyperLend reserve. There is no
  // HyperCore mid for it: it is priced from HyperLend's oracle and that price is used only while it stays within
  // ORACLE_ANCHOR_BAND of the HYPE mid (fail closed: otherwise it has no price and nothing paid in it is traded)
  kHYPE: { address: "0xfD739d4e423301CE9385c1fb8850539D657C296D", decimals: 18, hlCoin: null, oracle: "hyperlend", anchorCoin: "HYPE" },
  // KNTQ (Kinetiq), verified at HyperEVM block 52,351,320: 18 decimals, in the Nest KNTQ/USDC and Project X KNTQ/WHYPE
  // pools below. No HyperCore mid, no peg, no oracle: it is never a profit or borrow token, only a 3-hop intermediate
  KNTQ: { address: "0x000000000000780555bD0BCA3791f89f9542c2d6", decimals: 18, hlCoin: null },
};

/** Optional tokens enter the address book only when explicitly configured. Reserve oracles provide price discovery. */
export function loadHyperEvmTokens(env = process.env) {
  const tokens = { ...TOKENS };
  const used = new Set(Object.values(tokens).map(({ address }) => address.toLowerCase()));
  for (const symbol of ["beHYPE", "wstHYPE", "lstHYPE", "USDe", "sUSDe", "feUSD"]) {
    const value = env[`APEX_TOKEN_${symbol.toUpperCase()}_ADDRESS`]?.trim();
    if (!value || !ethers.isAddress(value) || used.has(value.toLowerCase())) continue;
    const address = ethers.getAddress(value);
    if (address === ethers.ZeroAddress) continue;
    tokens[symbol] = { address, decimals: 18, hlCoin: null };
    used.add(address.toLowerCase());
  }
  return tokens;
}

export async function readOperatorGas(rpc, operator, now) {
  try {
    const raw = operator && await rpc.call("eth_getBalance", [operator, "latest"]);
    if (typeof raw === "string" && /^0x(?:0|[1-9a-f][0-9a-f]{0,63})$/i.test(raw)) {
      return { operatorBalanceWei: BigInt(raw).toString(), gasObservedAtMs: now() };
    }
  } catch {
    // An unavailable reading must never inherit the timestamp of a successful one.
  }
  return { operatorBalanceWei: null, gasObservedAtMs: null };
}
// kHYPE / HYPE must sit in this band (NAV was 1.0288 on 2026-11-26) for the oracle price to be used
export const ORACLE_ANCHOR_BAND = { min: 0.9, max: 1.2 };
export const HYPERLEND = {
  pool: "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b",
  addressesProvider: "0x72c98246a98bfe64022a3190e7710e157497170c",
};
// Morpho Blue singleton on HyperEVM, verified 2026-11-25: returned by morpho() of the Felix USDT0 vault adapter
// 0x8A1B391b05A3B558234992cf76269Cc10bBF73B9; 15,582 bytes of code; flashLoan and liquidate selectors present;
// flash loans are fee-free. Idle balances then: ~457k WHYPE, 45.6 UBTC, 37.3 UETH, ~1.82M USDT0.
export const MORPHO_BLUE = "0x68e37dE8d93d3496ae143F2E900490f6280C57cD";
export const USDT0 = "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb";
// How each factory is asked for a pool (the fail-closed round-trip in inspectPool):
//   univ3              getPool(token0, token1, uint24 fee)
//   univ3_tickspacing  getPool(token0, token1, int24 tickSpacing)   (Ramses V3: a pool's fee() is set per pool and can
//                      change, so the tick spacing is the key; getPool with the fee reverts)
//   algebra            poolByPair(token0, token1)
//   algebra_integral   poolByPair(token0, token1), or customPoolByPair(deployer, token0, token1) for a custom pool whose
//                      deployer is pinned on its POOLS entry (KittenSwap)
export const FACTORIES = {
  projectx: { address: "0xff7b3e8c00e57ea31477c32a5b52a58eea47b072", kind: "univ3" },
  hyperswap: { address: "0xb1c0fa0b789320044a6f623cfe5ebda9562602e3", kind: "univ3" },
  nest: { address: "0xf77bd082c627aa54591cf2f2eaa811fd1ab3b1f3", kind: "algebra" },
  // Verified 2026-11-26: getPool(t0, t1, tickSpacing) returns the Ramses pools below; 3,423 bytes of code
  ramses: { address: "0x07e60782535752be279929e2dffdd136db2e6b45", kind: "univ3_tickspacing" },
  // Verified 2026-11-26: Algebra Integral factory (poolByPair, customPoolByPair, createCustomPool); 10,699 bytes
  kittenswap: { address: "0x5f95e92c338e6453111fc55ee66d4aafcce661a7", kind: "algebra_integral" },
  // PR-M2, verified at block 52,351,320. Hybra V4: a Slipstream-style factory keyed by tick spacing whose pools are
  // EIP-1167 clones with a 6-word slot0; Upheaval: a Uniswap V3 factory (getPool by fee)
  hybra4: { address: "0x32b9dA73215255d50D84FeB51540B75acC1324c2", kind: "univ3_tickspacing" },
  upheaval: { address: "0x2566163ea012C9E67c1C7080e0a073f20B548030", kind: "univ3" },
};
export const POOLS = [
  { label: "prjx_WHYPE_UBTC", dex: "projectx", address: "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525" },
  { label: "hyperswap_WHYPE_UBTC", dex: "hyperswap", address: "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7" },
  { label: "prjx_WHYPE_UETH", dex: "projectx", address: "0xaf80230eB13222DB743C21762f65A046bb5F5437" },
  { label: "nest_WHYPE_UETH", dex: "nest", address: "0x998007a512531d9081e116F85605C40d41Abd4f1" },
  // Added 2026-11-25 from factory getPool() enumeration (TVL at HYPE $57.7, BTC $58.6k, ETH $1.64k): every pool
  // with >= $50k, verified by inspectPool (factory round-trip, decimals, callback read from bytecode).
  { label: "prjx_WHYPE_USDT0_500", dex: "projectx", address: "0xBd19E19E4b70eB7F248695a42208bc1EdBBFb57D" },         // $448k, 5 bp
  { label: "hyperswap_WHYPE_USDT0_500", dex: "hyperswap", address: "0x337b56d87A6185cD46AF3Ac2cDF03CBC37070C30" },  // $361k, 5 bp
  { label: "prjx_UBTC_UETH", dex: "projectx", address: "0x6ae099fd8695c51f94954f93CA3FcB6C9BDdb2A4" },             // $307k
  { label: "prjx_UBTC_USDT0_500", dex: "projectx", address: "0xfd0cb41a4a28b5cA13affe65cd5924F461b3C850" },        // $126k, 5 bp
  { label: "hyperswap_WHYPE_UETH", dex: "hyperswap", address: "0x719D7F4388cb0eFb6A48F3c3266e443edCE6588a" },       // $77k
  { label: "prjx_WHYPE_USDT0", dex: "projectx", address: "0x161fB7d6c764f81DAE581E8a4981772750416727" },             // $69k
  { label: "hyperswap_WHYPE_USDT0", dex: "hyperswap", address: "0x56aBfaf40F5B7464e9cC8cFF1af13863D6914508" },      // $61k
  // Added 2026-11-26 (kit v2.1): the swap-back legs of the Morpho markets the keeper liquidates (research F, section 6),
  // each verified by inspectPool against the real chain (TVL at HYPE $61.6, BTC $60.9k, ETH $1.70k, kHYPE at NAV 1.0288).
  { label: "prjx_WHYPE_USDC_500", dex: "projectx", address: "0x6c9a33e3b592c0d65b3ba59355d5be0d38259285" },        // $13.8M, 5 bp
  { label: "prjx_WHYPE_USDC", dex: "projectx", address: "0x422e586c906eb241f784b4f5a633c2c7e59a2f54" },            // $4.84M, 30 bp
  { label: "nest_WHYPE_USDC", dex: "nest", address: "0xbe512f5881b85c48d9c17bc5bb2be047d156d696" },                // $7.31M, dynamic ~29 bp
  { label: "kitten_WHYPE_USDC", dex: "kittenswap", address: "0x65818645f86f5019680ad79ba7606943d672a5e9",          // $1.02M, custom pool
    customDeployer: "0xba7e994915fa95a534905dc9e2067d08bb2b19e1" },  // from the factory's CustomPool event at block 32,395,758
  { label: "ramses_USDC_USDT0", dex: "ramses", address: "0x46abbdfc675ffa9ddf032c64fee363745204e63e" },            // $352k, ts 1
  { label: "nest_USDC_USDT0", dex: "nest", address: "0x613bc619741354a6171692b04228c9640373e54b" },                // $325k, 0.2 bp
  { label: "prjx_USDC_USDT0", dex: "projectx", address: "0x94291bea4c3ac9dbe81615083bb9a028722eebec" },            // $114k, 1 bp
  { label: "nest_kHYPE_WHYPE", dex: "nest", address: "0xa83d60b1a9ca6dd1d0d2d9275c700114f2f3a8d6" },               // $4.21M, 1 bp
  { label: "prjx_kHYPE_WHYPE", dex: "projectx", address: "0xbe352daf66af94ccf2012a154a67daef95facb91" },           // $833k, 1 bp
  { label: "ramses_kHYPE_WHYPE", dex: "ramses", address: "0x705D5dDa03D170384Eb43eB1aA692a6FC548306f" },           // $182k, ts 1
  { label: "nest_UBTC_WHYPE", dex: "nest", address: "0xcd238eafadb112515910f8d09d94a90ac8c180fe" },                // $2.71M, dynamic ~29 bp
  { label: "nest_UBTC_USDC", dex: "nest", address: "0x10e8c38bf10f80316603011444d9a1ddc45781f5" },                 // $235k, dynamic ~16 bp
  { label: "ramses_UBTC_UETH", dex: "ramses", address: "0x21092837c89a1858aa7e6631fcf77a5f12c10218" },             // $497k, ts 10
  // Added PR-M2, each verified live at block 52,351,320 (bytecode or EIP-1167 implementation calls a supported callback,
  // factory round-trip, decimals). `fee` / `tickSpacing` here are pins: inspectPool refuses the pool if the chain differs.
  { label: "hybra4_WHYPE_USDC", dex: "hybra4", address: "0x4c3078122fe4f946a6dd3bff487c19661dea9314", tickSpacing: 50 },
  { label: "upheaval_WHYPE_USDT0_500", dex: "upheaval", address: "0x6df19a40aaf19d01c2616a1765d4d2a4842bffaf", fee: 500 },
  // the KittenSwap BASE pool of the pair (poolByPair, no customDeployer), next to the custom kitten_WHYPE_USDC above
  { label: "kitten_WHYPE_USDC_base", dex: "kittenswap", address: "0x12df9913e9e08453440e3c4b1ae73819160b513e" },
  { label: "hyperswap_WHYPE_USDC_3000", dex: "hyperswap", address: "0xe712d505572b3f84c1b4deb99e1beab9dd0e23c9", fee: 3000 },
  { label: "hybra4_WHYPE_USDT0", dex: "hybra4", address: "0xc22fad66665343d385608cc45d2e1484f9ba8d6b", tickSpacing: 50 },
  { label: "nest_KNTQ_USDC", dex: "nest", address: "0xf4106e8f30bfec809ac92c2508a363cb8fb90556" },
  { label: "prjx_KNTQ_WHYPE_10000", dex: "projectx", address: "0xd19a88824a363e9291a6d0fc3baafa93aafc12c5", fee: 10000 },
];

// WOOFi PMM on HyperEVM (PR-M2): WooRouterV2 and its WooPPV2. The executor reaches it through the sealed
// STEP_ROUTER_CALL step (exact approval, reset after). verifyWoofi() must pass at startup (router.wooPool() == pool,
// pool not paused) or every WOOFi leg stays off; V3 / Algebra scanning never depends on it.
export const WOOFI = {
  router: "0x4c4AF8DBc524681930a27b2F1Af5bcC8062E6fB7",
  pool: "0x5520385bFcf07Ec87C4c53A7d8d65595Dff69FA4",
};
// The pairs probed every block through Multicall3 (both directions)
export const WOOFI_PAIRS = [["WHYPE", "USDC"], ["UBTC", "USDC"], ["USDT0", "USDC"]];
// EIP-1167 minimal proxy runtime (45 bytes): delegates every call to the 20-byte implementation address
export const EIP1167_RUNTIME = /^0x363d3d373d3d3d363d73([0-9a-f]{40})5af43d82803e903d91602b57fd5bf3$/i;

// The executor implements exactly these pool callbacks. A pool whose bytecode calls anything else is refused.
export const SUPPORTED_CALLBACKS = {
  "0xfa461e33": "uniswapV3SwapCallback",
  "0x2c8958f6": "algebraSwapCallback",
  "0x23a69e75": "pancakeV3SwapCallback",
  "0xfa85398b": "hyperswapV3SwapCallback",
};
export const SMALL_BLOCK_GAS_FALLBACK = 3_000_000n;

const IFACE = {
  erc20: new ethers.Interface(["function decimals() view returns (uint8)", "function balanceOf(address) view returns (uint256)"]),
  pool: new ethers.Interface([
    "function token0() view returns (address)",
    "function token1() view returns (address)",
    "function fee() view returns (uint24)",
    "function factory() view returns (address)",
    "function slot0() view returns (uint160 sqrtPriceX96,int24 tick,uint16,uint16,uint16,uint8,bool)",
    "function globalState() view returns (uint160 price,int24 tick,uint16 lastFee,uint8 pluginConfig,uint16 communityFee,bool unlocked)",
    "function liquidity() view returns (uint128)",
    "function tickSpacing() view returns (int24)",
  ]),
  univ3Factory: new ethers.Interface(["function getPool(address,address,uint24) view returns (address)"]),
  tickSpacingFactory: new ethers.Interface(["function getPool(address,address,int24) view returns (address)"]),
  algebraFactory: new ethers.Interface(["function poolByPair(address,address) view returns (address)"]),
  algebraIntegralFactory: new ethers.Interface([
    "function poolByPair(address,address) view returns (address)",
    "function customPoolByPair(address,address,address) view returns (address)",
  ]),
  // Slipstream / Hybra V4 slot0 has 6 words (no feeProtocol); used by tests and tooling, the scan decodes by word
  slot0Slipstream: new ethers.Interface(["function slot0() view returns (uint160 sqrtPriceX96,int24 tick,uint16,uint16,uint16,bool)"]),
  wooRouter: new ethers.Interface([
    "function wooPool() view returns (address)",
    "function querySwap(address fromToken,address toToken,uint256 fromAmount) view returns (uint256 toAmount)",
    "function swap(address fromToken,address toToken,uint256 fromAmount,uint256 minToAmount,address to,address rebateTo) payable returns (uint256 realToAmount)",
  ]),
  wooPool: new ethers.Interface([
    "function paused() view returns (bool)",
    "function poolSize(address token) view returns (uint256)",
    "function query(address fromToken,address toToken,uint256 fromAmount) view returns (uint256 toAmount)",
  ]),
};
export { IFACE };

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// ---------------------------------------------------------------------------------------------------------------
// Redaction: private RPC endpoints carry their API key in the userinfo, the query string or the path
// (Chainstack https://host/<key>, QuickNode https://name.quiknode.pro/<token>/, Alchemy https://host/v2/<key>), and
// ethers / fetch errors embed the request URL in err.message. Every URL in a log line keeps only scheme://host.
// ---------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;

// A host the redacted line may show: a DNS name or IP literal with an optional numeric port. Anything else in the
// authority slot (e.g. "user:pass" of a malformed URL) is masked as well.
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

function redactUrlToken(token) {
  // Sentence punctuation right after a bare host, as in "(https://host)" or "https://host.", stays outside the parsed
  // URL. Only for a bare host: after a path, query or fragment everything up to the token's end is masked.
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) return redactCore(token);
  return redactCore(tok) + trailing;
}

function redactCore(tok) {
  const i = tok.indexOf("://");
  const scheme = tok.slice(0, i).toLowerCase();
  const rest = tok.slice(i + 3);
  // The authority ends at the FIRST / ? # ; (as a URL parser reads it), so nothing in the path, query or fragment
  // can ever be taken for the host; userinfo is whatever precedes the last @ INSIDE the authority.
  const end = rest.search(/[/?#;]/);
  let authority = end < 0 ? rest : rest.slice(0, end);
  const tail = end < 0 ? "" : rest.slice(end);
  let stripped = Boolean(tail && tail !== "/");
  const at = authority.lastIndexOf("@");
  let ambiguous = false;
  if (at >= 0) {
    authority = authority.slice(at + 1);
    stripped = true;
    // userinfo AND another @ in the path: a password with an unencoded "/" split it, so what follows the first @ may be
    // part of the password, not a host. Show no host at all.
    ambiguous = tail.split(/[?#]/)[0].includes("@");
  }
  const host = !ambiguous && SAFE_HOST.test(authority) ? authority : "***";
  if (host === "***") stripped = true;
  return stripped ? `${scheme}://${host}/***` : `${scheme}://${host}`;
}

/**
 * The text with every embedded URL reduced to scheme://host (userinfo, path, query and fragment become /***).
 * Accepts a string, an Error (its shortMessage, else its message, as ethers v6 sets them) or any value.
 * Never throws.
 */
export function redactUrl(text) {
  try {
    if (text == null) return "";
    let s;
    if (typeof text === "string") s = text;
    else if (typeof text === "object" && (typeof text.shortMessage === "string" || typeof text.message === "string")) {
      s = text.shortMessage || text.message;
    } else s = String(text);
    return s.replace(URL_TOKEN, redactUrlToken);
  } catch {
    return "[unprintable]";
  }
}

/** Redacted, then truncated (never the other way round: a cut URL could keep part of its key). */
export function errText(err, max = 160) {
  return redactUrl(err).slice(0, max);
}

// v2.4: secrets that are NOT URLs. redactUrl() only reduces URLs, but an untrusted RPC or revert message can also carry
// a bearer token, a provider API key, a key=value credential or a bare 64-hex secret on its own.
const SECRET_TEXT_PATTERNS = [
  [/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer ***"],
  [/\bBasic\s+[A-Za-z0-9+/=]{8,}/g, "Basic ***"],
  [/\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}/g, "sk-***"],
  [/\bgh[pousr]_[A-Za-z0-9]{16,}/g, "gh_***"],
  [/\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, "AKIA***"],
  [/\bxox[abposr]-[A-Za-z0-9-]{10,}/g, "xox-***"],
  [/\b((?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|secret|password|passwd|private[_-]?key)\s*[:=]\s*)[^\s"'`,;&)]+/gi, "$1***"],
  // quoted JSON pairs ({"apiKey":"..."}): exact credential key names only, so a field such as "collToken" is never touched
  [/("(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|token|secret|client[_-]?secret|password|passwd|authorization|auth|private[_-]?key|mnemonic|seed)"\s*:\s*)"[^"]*"/gi, "$1\"***\""],
];
const HEX64_TEXT = /\b(?:0x)?[0-9a-fA-F]{64}\b/g;

/**
 * redactUrl() plus the non-URL secret shapes above: bearer / basic credentials, sk- / gh*_ / AKIA / xox tokens,
 * key=value credentials, and (unless hex64 is false) every 64-hex literal (a private key looks exactly like one). For
 * untrusted text (RPC and revert messages) before it reaches a log line, an event or a status file. Never throws.
 */
export function sanitizeLogText(text, { hex64 = true } = {}) {
  try {
    let s = redactUrl(text);
    for (const [re, rep] of SECRET_TEXT_PATTERNS) s = s.replace(re, rep);
    if (hex64) s = s.replace(HEX64_TEXT, "0x<64hex>");
    return s;
  } catch {
    return "[unprintable]";
  }
}

/** Run fn over items with at most `limit` in flight; results keep the input order. */
export async function mapConcurrent(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const n = Math.max(1, Math.min(Math.floor(Number(limit)) || 1, items.length));
  await Promise.all(Array.from({ length: n }, async () => {
    for (;;) {
      const i = next++;
      if (i >= items.length) return;
      out[i] = await fn(items[i], i);
    }
  }));
  return out;
}

/**
 * Coalesce triggers of an async task: a trigger while the task runs queues exactly one more run, started as soon as
 * the current one finishes (a burst of new heads during a slow scan costs one rescan, and no head is silently dropped).
 * The task's errors go to onError; trigger() returns a promise that settles when the queue drains.
 */
export function createCoalescedRunner(task, { onError = () => {} } = {}) {
  let running = null;
  let queued = false;
  const stats = { runs: 0, coalesced: 0 };
  async function loop() {
    try {
      do {
        queued = false;
        stats.runs += 1;
        try {
          await task();
        } catch (err) {
          try {
            onError(err);
          } catch {
            // a failing logger must not stop the loop
          }
        }
      } while (queued);
    } finally {
      running = null;
    }
  }
  function trigger() {
    if (running) {
      if (!queued) stats.coalesced += 1;
      queued = true;
      return running;
    }
    running = loop();
    return running;
  }
  return { trigger, isRunning: () => Boolean(running), stats: () => ({ ...stats }) };
}

/** A transport-level failure (network, timeout, non-JSON body, rate limit after every retry): another endpoint may
 * answer. A JSON-RPC error (an execution revert, a bad parameter) is a real answer and is never failed over. */
function transportError(message, { cause = null, network = false } = {}) {
  const e = new Error(message);
  e.transport = true;
  e.network = network;                                // the endpoint did not answer at all (vs a malformed answer)
  if (cause) e.cause = cause;
  return e;
}

/**
 * JSON-RPC client. `call(method, params)` for one request; `batch([[method, params], ...])` sends one HTTP POST
 * (falls back to sequential calls if the endpoint refuses batches). Retries rate limits (-32005 / 429) with backoff.
 * Transport failures carry err.transport = true (see makeFailoverRpc). `url` is the endpoint; log only `redacted`.
 */
export function makeRpc(url, { timeoutMs = 8000, retries = 6, userAgent = "APEX-MEV/2.2" } = {}) {
  let id = 1;
  let batchOk = true;
  async function post(body) {
    for (let attempt = 0; attempt <= retries; attempt++) {
      let res;
      try {
        res = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", "User-Agent": userAgent },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(timeoutMs),
        });
      } catch (err) {
        if (attempt === retries) throw transportError(`RPC transport error: ${errText(err, 120)}`, { cause: err, network: true });
        await sleep(200 * (attempt + 1));
        continue;
      }
      let text;
      try {
        text = await res.text();
      } catch (err) {
        if (attempt === retries) throw transportError(`RPC body read error: ${errText(err, 120)}`, { cause: err, network: true });
        await sleep(200 * (attempt + 1));
        continue;
      }
      const limited = res.status === 429 || text.includes('"code":-32005') || text.includes("rate limited");
      if (limited) {
        if (attempt === retries) throw transportError(`RPC ${res.status}: rate limited after ${retries + 1} attempts`, { network: true });
        await sleep(250 * 2 ** attempt);
        continue;
      }
      try {
        return JSON.parse(text);
      } catch {
        // an HTML 5xx from a proxy or load balancer means the node is down: fail fast (network) so failover moves on
        throw transportError(`RPC ${res.status}: ${redactUrl(text).slice(0, 120)}`, { network: res.status >= 500 });
      }
    }
    throw transportError("RPC retries exhausted", { network: true });
  }
  async function call(method, params = []) {
    const out = await post({ jsonrpc: "2.0", id: id++, method, params });
    if (out?.error) {
      const e = new Error(out.error.message || "rpc error");
      e.code = out.error.code;
      e.data = out.error.data;
      throw e;
    }
    return out?.result;
  }
  async function batch(reqs) {
    if (reqs.length === 0) return [];
    if (batchOk && reqs.length > 1) {
      const body = reqs.map(([m, p]) => ({ jsonrpc: "2.0", id: id++, method: m, params: p }));
      try {
        const out = await post(body);              // a thrown network error propagates (batching stays on)
        if (Array.isArray(out)) {
          const byId = new Map(out.map((r) => [r.id, r]));
          return body.map((b) => {
            const r = byId.get(b.id);
            return r && !r.error ? { ok: true, result: r.result } : { ok: false, error: r?.error || { message: "missing" } };
          });
        }
        batchOk = false;                           // endpoint answered a batch with a single object: no batching
      } catch (err) {
        // The endpoint did not answer at all: every request fails now (fast, so a failover can move on) rather than
        // retrying each one in turn. A malformed answer (e.g. a batch too large) falls back to single calls this round.
        if (err?.network) return reqs.map(() => ({ ok: false, error: { message: err.message, transport: true } }));
      }
    }
    const results = [];
    for (const [m, p] of reqs) {
      try {
        results.push({ ok: true, result: await call(m, p) });
      } catch (err) {
        results.push({ ok: false, error: { message: err.message, code: err.code, data: err.data, transport: Boolean(err.transport) } });
      }
    }
    return results;
  }
  return { call, batch, url, redacted: redactUrl(url) };
}

/**
 * Several JSON-RPC endpoints behind one rpc interface (APEX_HYPEREVM_RPC_URLS). Requests go to the active endpoint; a
 * transport failure moves to the next one, and the primary (the first URL) is retried first again `primaryRetryMs`
 * after a switch. A JSON-RPC error (a revert, an invalid parameter) is an answer, not an outage: it is returned as is.
 * Read paths only: transactions are sent through the keeper's ethers provider (see hyperevm_ws_keeper.mjs).
 */
export function makeFailoverRpc(urls, { onSwitch = () => {}, now = () => Date.now(), primaryRetryMs = 60_000, clientFactory = makeRpc, ...opts } = {}) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) throw new Error("makeFailoverRpc needs at least one URL");
  const clients = list.map((u) => clientFactory(u, opts));
  let active = 0;
  let lastPrimaryProbeAt = 0;
  function order() {
    let start = active;
    if (active !== 0 && now() - lastPrimaryProbeAt >= primaryRetryMs) {
      // at most ONE primary probe per window: stamped the moment it is chosen, so concurrent requests and a primary
      // that stays down never turn into a probe on every request
      lastPrimaryProbeAt = now();
      start = 0;
    }
    return clients.map((_, i) => (start + i) % clients.length);
  }
  function settle(idx, err) {
    if (idx === active) return;
    const from = active;
    active = idx;
    if (idx !== 0) lastPrimaryProbeAt = now();          // the first probe of the primary is one window after the switch
    try {
      onSwitch({ from: clients[from].redacted ?? redactUrl(list[from]), to: clients[idx].redacted ?? redactUrl(list[idx]), reason: err ? errText(err, 120) : "primary back" });
    } catch {
      // logging only
    }
  }
  async function call(method, params = []) {
    let lastErr = null;
    for (const idx of order()) {
      try {
        const r = await clients[idx].call(method, params);
        settle(idx, lastErr);
        return r;
      } catch (err) {
        if (!err?.transport) {
          settle(idx, lastErr);
          throw err;                                  // a real JSON-RPC answer: never retried elsewhere
        }
        lastErr = err;
      }
    }
    throw lastErr;
  }
  async function batch(reqs) {
    if (!reqs.length) return [];
    let last = null;
    let lastErr = null;
    for (const idx of order()) {
      const res = await clients[idx].batch(reqs);
      const down = res.length > 0 && res.every((r) => !r.ok && r.error?.transport);
      if (!down) {
        settle(idx, lastErr);
        return res;
      }
      last = res;
      lastErr = new Error(res[0]?.error?.message || "transport");
    }
    return last;
  }
  return {
    call, batch, urls: list, redactedUrls: clients.map((c, i) => c.redacted ?? redactUrl(list[i])),
    get url() { return list[active]; },
    get redacted() { return clients[active].redacted ?? redactUrl(list[active]); },
    activeIndex: () => active,
  };
}

/** The ordered, de-duplicated endpoint list: APEX_HYPEREVM_RPC_URLS (comma-separated), else APEX_HYPEREVM_RPC_URL,
 * else the public endpoint. */
export function rpcUrlsFromEnv(env = process.env) {
  const many = String(env.APEX_HYPEREVM_RPC_URLS || "").split(",").map((s) => s.trim()).filter(Boolean);
  const one = String(env.APEX_HYPEREVM_RPC_URL || "").trim();
  const urls = many.length ? many : one ? [one] : [PUBLIC_RPC];
  return [...new Set(urls)];
}

/** An rpc-compatible adapter over any EIP-1193 provider (hardhat in tests). */
export function rpcFromEip1193(provider) {
  async function call(method, params = []) {
    return provider.request({ method, params });
  }
  async function batch(reqs) {
    const out = [];
    for (const [m, p] of reqs) {
      try {
        out.push({ ok: true, result: await call(m, p) });
      } catch (err) {
        out.push({ ok: false, error: { message: err.message, data: err.data } });
      }
    }
    return out;
  }
  return { call, batch, url: "eip1193", redacted: "eip1193" };
}

export function ethCall(to, iface, fn, args = []) {
  return ["eth_call", [{ to, data: iface.encodeFunctionData(fn, args) }, "latest"]];
}

export function decodeResult(iface, fn, r) {
  if (!r?.ok || typeof r.result !== "string" || r.result === "0x") return null;
  try {
    return iface.decodeFunctionResult(fn, r.result);
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Multicall3 batched reads (canonical address; 3,808 bytes on HyperEVM, verified 2026-11-26 and 2026-11-27)
// ---------------------------------------------------------------------------------------------------------------
export const MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11";
const MC3 = new ethers.Interface([
  "function aggregate3((address target,bool allowFailure,bytes callData)[] calls) payable returns ((bool success,bytes returnData)[] returnData)",
]);
const multicallProbe = new WeakMap();

/** Whether Multicall3 has code on this rpc's chain. Cached per rpc object; a failed probe is not cached. */
export async function hasMulticall3(rpc) {
  if (multicallProbe.has(rpc)) return multicallProbe.get(rpc);
  try {
    const code = await rpc.call("eth_getCode", [MULTICALL3, "latest"]);
    const ok = typeof code === "string" && code.length > 2;
    multicallProbe.set(rpc, ok);
    return ok;
  } catch {
    return false;
  }
}

/**
 * Read many eth_calls ([method, params] requests as ethCall() builds them) with one aggregate3 eth_call per
 * `chunkSize` reads (chunks in parallel), each read allowed to fail on its own. Returns results aligned with `calls`,
 * in rpc.batch's { ok, result } / { ok: false, error } shape. Without Multicall3 (a mock or a bare test chain), or
 * when an aggregate3 call itself fails, the reads go out as plain JSON-RPC batches instead. Requests that are not a
 * plain eth_call (another method, or one carrying state overrides) always go through rpc.batch.
 */
export async function readManyMulticall(rpc, calls, { chunkSize = 200, batchChunk = 40, blockTag = "latest", useMulticall = null, gas = 25_000_000 } = {}) {
  if (!calls.length) return [];
  const out = new Array(calls.length);
  const viaMc = [];
  const other = [];
  calls.forEach((c, i) => {
    const tx = c?.[0] === "eth_call" ? c[1]?.[0] : null;
    (tx?.to && typeof tx.data === "string" && c[1].length <= 2 ? viaMc : other).push(i);
  });
  async function batchInto(idx) {
    for (let i = 0; i < idx.length; i += batchChunk) {
      const part = idx.slice(i, i + batchChunk);
      let res = [];
      try {
        res = await rpc.batch(part.map((k) => calls[k]));
      } catch (err) {
        res = part.map(() => ({ ok: false, error: { message: errText(err, 120) } }));
      }
      part.forEach((k, j) => {
        out[k] = res?.[j] || { ok: false, error: { message: "missing" } };
      });
    }
  }
  const useMc = viaMc.length > 1 && (useMulticall ?? (await hasMulticall3(rpc)));
  const tasks = [];
  if (useMc) {
    const size = Math.max(1, Math.floor(chunkSize));
    for (let i = 0; i < viaMc.length; i += size) {
      const idx = viaMc.slice(i, i + size);
      tasks.push((async () => {
        try {
          const data = MC3.encodeFunctionData("aggregate3", [idx.map((k) => [calls[k][1][0].to, true, calls[k][1][0].data])]);
          const res = await rpc.call("eth_call", [{ to: MULTICALL3, data, gas: ethers.toQuantity(gas) }, blockTag]);
          const [rows] = MC3.decodeFunctionResult("aggregate3", res);
          if (rows.length !== idx.length) throw new Error("aggregate3 returned a different number of results");
          rows.forEach((r, j) => {
            out[idx[j]] = r.success ? { ok: true, result: r.returnData } : { ok: false, error: { message: "revert", data: r.returnData } };
          });
        } catch {
          await batchInto(idx);                      // the multicall itself failed: plain batches for this chunk
        }
      })());
    }
  } else {
    other.push(...viaMc);
  }
  tasks.push(batchInto(other));
  await Promise.all(tasks);
  return out;
}

/** PUSH4 constants in runtime bytecode (selectors the code may call or dispatch on). */
export function push4Selectors(code) {
  const b = Buffer.from(String(code || "0x").replace(/^0x/, ""), "hex");
  const found = new Set();
  for (let i = 0; i < b.length; i++) {
    const op = b[i];
    if (op === 0x63) {
      found.add("0x" + b.subarray(i + 1, i + 5).toString("hex"));
      i += 4;
    } else if (op >= 0x60 && op <= 0x7f) {
      i += op - 0x5f;
    }
  }
  return found;
}

/**
 * The factory call that must return `pool.address` for this pool (see FACTORIES), as { req, iface, fn }, or
 * { error } when the factory kind is unknown or the lookup key (fee, tick spacing, deployer) is missing.
 */
export function factoryLookup(fac, pool, { token0, token1, fee, tickSpacing }) {
  switch (fac?.kind) {
    case "univ3":
      if (fee == null) return { error: "fee unreadable: no factory lookup key" };
      return { req: ethCall(fac.address, IFACE.univ3Factory, "getPool", [token0, token1, fee]), iface: IFACE.univ3Factory, fn: "getPool" };
    case "univ3_tickspacing":
      if (tickSpacing == null) return { error: "tickSpacing unreadable: no factory lookup key" };
      return { req: ethCall(fac.address, IFACE.tickSpacingFactory, "getPool", [token0, token1, tickSpacing]), iface: IFACE.tickSpacingFactory, fn: "getPool" };
    case "algebra":
      return { req: ethCall(fac.address, IFACE.algebraFactory, "poolByPair", [token0, token1]), iface: IFACE.algebraFactory, fn: "poolByPair" };
    case "algebra_integral":
      if (pool.customDeployer) {
        if (!ethers.isAddress(pool.customDeployer)) return { error: `customDeployer ${pool.customDeployer} is not an address` };
        return {
          req: ethCall(fac.address, IFACE.algebraIntegralFactory, "customPoolByPair", [pool.customDeployer, token0, token1]),
          iface: IFACE.algebraIntegralFactory, fn: "customPoolByPair",
        };
      }
      return { req: ethCall(fac.address, IFACE.algebraIntegralFactory, "poolByPair", [token0, token1]), iface: IFACE.algebraIntegralFactory, fn: "poolByPair" };
    default:
      return { error: `unknown factory kind ${fac?.kind}` };
  }
}

/**
 * Introspect a pool: tokens, decimals, fee, factory round-trip and the swap-callback it calls.
 * Returns { ok, reasons[], ...meta }. ok=false pools must never be whitelisted or traded.
 */
export async function inspectPool(rpc, pool) {
  const reasons = [];
  const [code, t0, t1, fee, fac, ts] = await rpc.batch([
    ["eth_getCode", [pool.address, "latest"]],
    ethCall(pool.address, IFACE.pool, "token0"),
    ethCall(pool.address, IFACE.pool, "token1"),
    ethCall(pool.address, IFACE.pool, "fee"),
    ethCall(pool.address, IFACE.pool, "factory"),
    ethCall(pool.address, IFACE.pool, "tickSpacing"),
  ]);
  const codeHex = code?.ok ? code.result : "0x";
  if (!codeHex || codeHex.length <= 4) reasons.push("no bytecode");
  const token0 = decodeResult(IFACE.pool, "token0", t0)?.[0];
  const token1 = decodeResult(IFACE.pool, "token1", t1)?.[0];
  const feeVal = decodeResult(IFACE.pool, "fee", fee)?.[0];
  const factory = decodeResult(IFACE.pool, "factory", fac)?.[0];
  const tickSpacing = decodeResult(IFACE.pool, "tickSpacing", ts)?.[0];
  if (!token0 || !token1) reasons.push("token0/token1 unreadable");
  // Pins on the address-book entry (PR-M2): a fee or tick spacing other than the verified one is refused
  if (pool.fee != null && (feeVal == null || Number(feeVal) !== Number(pool.fee))) reasons.push(`fee ${feeVal ?? "unreadable"} is not the pinned ${pool.fee}`);
  if (pool.tickSpacing != null && (tickSpacing == null || Number(tickSpacing) !== Number(pool.tickSpacing))) {
    reasons.push(`tickSpacing ${tickSpacing ?? "unreadable"} is not the pinned ${pool.tickSpacing}`);
  }

  // EIP-1167 minimal proxy (Hybra V4 clones): its own 45 bytes call nothing, so the callback the pool will make is
  // read from the implementation's bytecode. No implementation code, or a proxy of a proxy, fails closed.
  let callbackCode = codeHex;
  let proxyImpl = null;
  const clone = EIP1167_RUNTIME.exec(String(codeHex || ""));
  if (clone) {
    proxyImpl = ethers.getAddress(`0x${clone[1]}`);
    let impl = null;
    try {
      [impl] = await rpc.batch([["eth_getCode", [proxyImpl, "latest"]]]);
    } catch {
      impl = null;
    }
    callbackCode = impl?.ok && typeof impl.result === "string" ? impl.result : "0x";
    if (!callbackCode || callbackCode.length <= 4) reasons.push(`EIP-1167 implementation ${proxyImpl} has no bytecode`);
    else if (EIP1167_RUNTIME.test(callbackCode)) {
      reasons.push(`EIP-1167 implementation ${proxyImpl} is itself a proxy`);
      callbackCode = "0x";
    }
  }

  const sels = push4Selectors(callbackCode);
  const callbacks = [...sels].filter((s) => SUPPORTED_CALLBACKS[s]).map((s) => SUPPORTED_CALLBACKS[s]);
  if (callbacks.length !== 1) reasons.push(callbacks.length === 0 ? "pool calls no swap callback the executor implements" : `ambiguous callbacks ${callbacks.join(",")}`);
  const isAlgebra = callbacks[0] === "algebraSwapCallback";

  const expectFactory = FACTORIES[pool.dex];
  if (!expectFactory) reasons.push(`unknown dex ${pool.dex}: no factory to verify against`);
  if (expectFactory && factory && factory.toLowerCase() !== expectFactory.address.toLowerCase()) {
    reasons.push(`factory ${factory} is not the expected ${pool.dex} factory`);
  }
  let roundTrip = null;
  if (expectFactory && token0 && token1) {
    const look = factoryLookup(expectFactory, pool, { token0, token1, fee: feeVal, tickSpacing });
    if (look.error) {
      reasons.push(`factory round-trip impossible: ${look.error}`);
    } else {
      const [r] = await rpc.batch([look.req]);
      roundTrip = decodeResult(look.iface, look.fn, r)?.[0] || null;
      if (!roundTrip || roundTrip.toLowerCase() !== pool.address.toLowerCase()) reasons.push("factory round-trip does not return this pool");
    }
  }
  let dec0 = null;
  let dec1 = null;
  if (token0 && token1) {
    const [d0, d1] = await rpc.batch([ethCall(token0, IFACE.erc20, "decimals"), ethCall(token1, IFACE.erc20, "decimals")]);
    dec0 = decodeResult(IFACE.erc20, "decimals", d0)?.[0];
    dec1 = decodeResult(IFACE.erc20, "decimals", d1)?.[0];
    if (dec0 == null || dec1 == null) reasons.push("token decimals unreadable");
  }
  return {
    ...pool,
    ok: reasons.length === 0,
    reasons,
    token0: token0?.toLowerCase() || null,
    token1: token1?.toLowerCase() || null,
    decimals0: dec0 == null ? null : Number(dec0),
    decimals1: dec1 == null ? null : Number(dec1),
    feePpm: feeVal == null ? null : Number(feeVal),
    tickSpacing: tickSpacing == null ? null : Number(tickSpacing),
    factory: factory || null,
    callback: callbacks[0] || null,
    isAlgebra,
    proxyImpl,
  };
}

/** sqrtPriceX96 requests for a set of inspected pools (slot0 for V3, globalState for Algebra). */
export function priceRequests(pools) {
  return pools.map((p) => (p.isAlgebra ? ethCall(p.address, IFACE.pool, "globalState") : ethCall(p.address, IFACE.pool, "slot0")));
}

/** liquidity() requests (in-range liquidity, the same uint128 on V3, Slipstream and Algebra pools). */
export function liquidityRequests(pools) {
  return pools.map((p) => ethCall(p.address, IFACE.pool, "liquidity"));
}

/** The i-th 32-byte word of ABI-encoded return data as a BigInt, or null when the data is too short or not hex. */
export function abiWord(hex, i) {
  if (typeof hex !== "string" || !/^0x[0-9a-fA-F]*$/.test(hex) || hex.length < 2 + 64 * (i + 1)) return null;
  return BigInt(`0x${hex.slice(2 + 64 * i, 2 + 64 * (i + 1))}`);
}

/**
 * The head of slot0() / globalState(): { sqrtPriceX96, tick }, read word by word, so the 7-word Uniswap V3 slot0
 * (224 bytes), the 6-word Slipstream / Hybra V4 slot0 (192 bytes) and Algebra's globalState all decode the same way
 * (a whole-tuple decode of a 6-word slot0 as the 7-word one fails with BUFFER_OVERRUN). A first word that is not a
 * clean uint160 (high bits set) is no price (fail closed); a tick that is not a clean int24 is null.
 */
export function decodePoolHead(r) {
  const hex = r?.ok ? r.result : null;
  const w0 = abiWord(hex, 0);
  if (w0 == null || w0 >> 160n !== 0n || w0 === 0n) return null;
  const w1 = abiWord(hex, 1);
  let tick = null;
  if (w1 != null) {
    const t = BigInt.asIntN(256, w1);
    if (t >= -(2n ** 23n) && t < 2n ** 23n) tick = Number(t);
  }
  return { sqrtPriceX96: w0, tick };
}

export function decodeSqrtPrice(pool, r) {
  return decodePoolHead(r)?.sqrtPriceX96 ?? 0n;
}

/** liquidity() as a BigInt, or null (unreadable, or not a clean uint128). */
export function decodeLiquidity(r) {
  const w = r?.ok ? abiWord(r.result, 0) : null;
  return w == null || w >> 128n !== 0n ? null : w;
}

/**
 * WOOFi startup check (fail closed, never throws): the router has code, router.wooPool() is the pool in the address
 * book and the pool is not paused. { ok: true } or { ok: false, reason, mismatch?, retry? }. A mismatch means the
 * address book is wrong (never retried); anything unreadable or a paused pool is retried later.
 */
export async function verifyWoofi(rpc, woofi = WOOFI) {
  let res;
  try {
    res = await rpc.batch([
      ["eth_getCode", [woofi.router, "latest"]],
      ethCall(woofi.router, IFACE.wooRouter, "wooPool"),
      ethCall(woofi.pool, IFACE.wooPool, "paused"),
    ]);
  } catch (err) {
    return { ok: false, retry: true, reason: `WOOFI_UNREADABLE: ${errText(err, 100)}` };
  }
  const code = res?.[0]?.ok ? res[0].result : "0x";
  if (typeof code !== "string" || code.length <= 4) return { ok: false, retry: true, reason: "WOOFI_ROUTER_NO_BYTECODE" };
  const onchainPool = decodeResult(IFACE.wooRouter, "wooPool", res[1])?.[0] || null;
  if (!onchainPool) return { ok: false, retry: true, reason: "WOOFI_POOL_UNREADABLE: router.wooPool() did not answer" };
  if (onchainPool.toLowerCase() !== woofi.pool.toLowerCase()) {
    return { ok: false, mismatch: true, reason: `WOOFI_POOL_MISMATCH: router.wooPool() is ${onchainPool}, address book has ${woofi.pool}` };
  }
  const paused = decodeResult(IFACE.wooPool, "paused", res[2])?.[0];
  if (paused !== false) return { ok: false, retry: true, paused: paused === true, reason: paused === true ? "WOOFI_PAUSED" : "WOOFI_PAUSED_UNREADABLE" };
  return { ok: true, router: ethers.getAddress(woofi.router), pool: ethers.getAddress(onchainPool) };
}

/** Human price of token0 in token1 from sqrtPriceX96 (float, for ranking and USD conversion only). */
export function priceToken0InToken1(sqrtP, dec0, dec1) {
  const s = Number(sqrtP) / 2 ** 96;
  return s * s * 10 ** (dec0 - dec1);
}

export function loadArtifact() {
  if (!fs.existsSync(ARTIFACT_PATH)) return null;
  const a = JSON.parse(fs.readFileSync(ARTIFACT_PATH, "utf-8"));
  if (!Array.isArray(a.abi) || typeof a.bytecode !== "string" || typeof a.deployedBytecode !== "string") return null;
  return a;
}

/** The revert payload (0x...) inside any RPC / ethers error shape, or null. */
export function revertDataOf(err) {
  let e = err;
  for (let i = 0; i < 6 && e; i++) {
    for (const d of [e.data, e?.data?.data, e?.info?.error?.data, e?.error?.data]) {
      if (typeof d === "string" && /^0x[0-9a-fA-F]{8,}$/.test(d)) return d;
    }
    e = e.error || e.info?.error || e.cause;
  }
  const m = String(err?.message || "").match(/0x[0-9a-fA-F]{8,}/);
  return m ? m[0] : null;
}

/** Decode an executor revert (custom errors) from an ethers error. */
export function decodeRevert(iface, err) {
  let e = err;
  for (let i = 0; i < 6 && e; i++) {
    const d = typeof e.data === "string" ? e.data : typeof e?.data?.data === "string" ? e.data.data : e?.info?.error?.data;
    if (typeof d === "string" && d.startsWith("0x") && d.length >= 10) {
      try {
        const p = iface.parseError(d);
        if (p) return { name: p.name, args: p.args, data: d };
      } catch {
        // not one of ours
      }
      return { name: "UNKNOWN", args: [], data: d };
    }
    e = e.error || e.info?.error || e.cause;
  }
  return { name: "NO_DATA", args: [], data: null, message: errText(err, 160) };
}

export async function fetchHlMids({ fetchImpl = fetch, timeoutMs = 4000 } = {}) {
  const r = await fetchImpl(`${HL_API}/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ type: "allMids" }),
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!r.ok) throw new Error(`allMids HTTP ${r.status}`);
  const j = await r.json();
  const out = {};
  for (const [k, v] of Object.entries(j || {})) {
    const n = Number(v);
    if (Number.isFinite(n) && n > 0) out[k] = n;
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// Hyperliquid L1 action signing (phantom agent), byte-compatible with the official SDK and ccxt's action_hash.
// ---------------------------------------------------------------------------------------------------------------

/** Minimal msgpack encoder for the small maps L1 actions use (string keys; string / bool / small int values). */
export function msgpackEncode(value) {
  const parts = [];
  const enc = (v) => {
    if (v === true) parts.push(Buffer.from([0xc3]));
    else if (v === false) parts.push(Buffer.from([0xc2]));
    else if (v === null) parts.push(Buffer.from([0xc0]));
    else if (typeof v === "string") {
      const b = Buffer.from(v, "utf-8");
      if (b.length < 32) parts.push(Buffer.from([0xa0 | b.length]));
      else if (b.length < 256) parts.push(Buffer.from([0xd9, b.length]));
      else throw new Error("string too long");
      parts.push(b);
    } else if (typeof v === "number" && Number.isInteger(v) && v >= 0 && v < 128) {
      parts.push(Buffer.from([v]));
    } else if (typeof v === "object" && !Array.isArray(v)) {
      const keys = Object.keys(v);
      if (keys.length >= 16) throw new Error("map too large");
      parts.push(Buffer.from([0x80 | keys.length]));
      for (const k of keys) {
        enc(k);
        enc(v[k]);
      }
    } else {
      throw new Error(`unsupported msgpack value ${typeof v}`);
    }
  };
  enc(value);
  return Buffer.concat(parts);
}

export function l1ActionHash(action, nonce, vaultAddress = null) {
  const nonceBuf = Buffer.from(BigInt(nonce).toString(16).padStart(16, "0"), "hex");
  const vault = vaultAddress ? Buffer.concat([Buffer.from([1]), Buffer.from(vaultAddress.replace(/^0x/, ""), "hex")]) : Buffer.from([0]);
  return ethers.keccak256(Buffer.concat([msgpackEncode(action), nonceBuf, vault]));
}

export async function signL1Action(wallet, action, nonce, { mainnet = true } = {}) {
  const connectionId = l1ActionHash(action, nonce);
  const domain = { name: "Exchange", version: "1", chainId: 1337, verifyingContract: ethers.ZeroAddress };
  const types = { Agent: [{ name: "source", type: "string" }, { name: "connectionId", type: "bytes32" }] };
  const sig = ethers.Signature.from(await wallet.signTypedData(domain, types, { source: mainnet ? "a" : "b", connectionId }));
  return { r: sig.r, s: sig.s, v: sig.v };
}
