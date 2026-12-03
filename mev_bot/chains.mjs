import { ethers } from "ethers";
import { HYPERLEND, MORPHO_BLUE } from "./hyperevm_common.mjs";

export const ACTIVE_SCAN = "ACTIVE_SCAN";
export const PASSIVE_CRASH_WATCHDOG = "PASSIVE_CRASH_WATCHDOG";
export const SEALED_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642";

function profile(chainId, nativeToken, floor, paths, dexes, options = {}) {
  return Object.freeze({
    chainId, nativeToken, gasFloorWei: ethers.parseEther(floor),
    paths: Object.freeze(paths), dexes: Object.freeze(dexes),
    mode: ACTIVE_SCAN, oev: "OPEN_NO_SVR", ...options,
  });
}

// Aave V3 Pool proxies are from the Aave Address Book. Greenfield paths require an explicit market.
export const CHAIN_PROFILES = Object.freeze({
  avalanche: profile(43114, "AVAX", "0.50", ["A", "C", "D"], ["Uniswap V3", "Pharaoh", "Trader Joe V3"], {
    aavePool: "0x794a61358D6845594F94dc1DB02A252b5b4814aD", pgaBlockMs: 1050, minNetUsd: "0.25",
  }),
  xlayer: profile(196, "OKB", "0.10", ["A", "C", "D", "E"], ["Uniswap V3"], {
    aavePool: "0xE3F3Caefdd7180F884c01E57f65Df979Af84f116", morphoFlashFeeBps: 0, rollup: true, minNetUsd: "0.08",
  }),
  flare: profile(14, "FLR", "250", ["A", "D", "E"], ["SparkDEX Algebra"], {
    oev: "FTSOV2_ZERO_LEAKAGE", morphoMarket: "FXRP/WFLR", algebraStep: "STEP_ALGEBRA_POOL", minNetUsd: "0.08",
  }),
  hyperevm: profile(999, "HYPE", "0.50", ["A", "C", "D", "E"], ["Project X", "HyperSwap", "Nest"], {
    aavePool: HYPERLEND.pool, morpho: MORPHO_BLUE, minNetUsd: "0.08",
  }),
  plasma: profile(9745, "XPL", "1.0", ["C"], [], {
    aavePool: "0x925a2A7214Ed92428B5b1B090F80b25700095e12", referenceBorrowBookUsd: 425_000_000,
    mode: PASSIVE_CRASH_WATCHDOG, minimumPollMs: 15_000,
  }),
  robinhood: profile(4663, "ETH", "0.02", ["A", "E"], [], { greenfield: true, rollup: true }),
  arc: profile(5042, "USDC", "25", ["A", "E"], [], { greenfield: true }),
});

export function getChainProfile(key) {
  return Object.hasOwn(CHAIN_PROFILES, key) ? CHAIN_PROFILES[key] : undefined;
}

export function uint(value) {
  if (typeof value !== "string" || !/^\d{1,78}$/.test(value)) throw new Error("INVALID_UINT");
  const amount = BigInt(value);
  if (amount > ethers.MaxUint256) throw new Error("INVALID_UINT");
  return amount;
}

export function address(value) {
  const normalized = ethers.getAddress(value);
  if (normalized === ethers.ZeroAddress) throw new Error("ZERO_ADDRESS");
  return normalized;
}

/** APEX_CHAIN_<NAME>_MORPHO: unset = the profile's lender, "none" = no Morpho (Path C uses the Aave flash), else an address. */
function morphoLender(value, fallback) {
  if (value === undefined) return fallback ?? null;
  return value.trim().toLowerCase() === "none" ? null : address(value);
}

function rpcUrls(value = "") {
  const urls = [...new Set(value.split(",").map((url) => url.trim()).filter(Boolean))];
  for (const url of urls) {
    if (!["http:", "https:"].includes(new URL(url).protocol)) throw new Error("INVALID_RPC_URL");
  }
  return urls;
}

export function loadMultiChainConfig(env = process.env) {
  const liveArmed = env.APEX_MULTICHAIN_LIVE_ARMED === "1";
  const chains = Object.fromEntries(Object.entries(CHAIN_PROFILES).map(([name, chainProfile]) => {
    const prefix = `APEX_CHAIN_${name.toUpperCase()}_`;
    const setting = (key) => env[prefix + key] || undefined;
    const enabled = setting("ENABLED") === "1";
    const base = { name, profile: chainProfile, enabled, liveArmed };
    try {
      const floor = uint(setting("GAS_FLOOR_WEI") ?? "0");
      return [name, {
        ...base,
        rpcUrls: rpcUrls(setting("RPC_URLS")),
        executor: setting("EXECUTOR") ? address(setting("EXECUTOR")) : null,
        treasury: setting("TREASURY") ? address(setting("TREASURY")) : null,
        operator: setting("OPERATOR") ? address(setting("OPERATOR")) : null,
        gasFloorWei: floor > chainProfile.gasFloorWei ? floor : chainProfile.gasFloorWei,
        maxDailyGasWei: uint(setting("MAX_DAILY_GAS_WEI") ?? "0"),
        maxBaseFeeWei: uint(setting("MAX_BASE_FEE_WEI") ?? "100000000000"),
        priorityWei: uint(setting("PRIORITY_FEE_WEI") ?? "0"),
        rollupFeeWei: uint(setting("ROLLUP_FEE_WEI") ?? "0"),
        minNetUsdE18: ethers.parseEther(setting("MIN_NET_USD") ?? chainProfile.minNetUsd ?? "1"),
        morpho: morphoLender(setting("MORPHO"), chainProfile.morpho),
        nativeUsdFeed: setting("NATIVE_USD_FEED") ? address(setting("NATIVE_USD_FEED")) : null,
        routes: JSON.parse(setting("ROUTES_JSON") ?? "[]"),
        routesFile: setting("ROUTES_FILE"),
      }];
    } catch {
      return [name, { ...base, error: "CHAIN_CONFIG_INVALID" }];
    }
  }));
  return { liveArmed, chains };
}
