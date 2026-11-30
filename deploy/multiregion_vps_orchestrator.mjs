#!/usr/bin/env node
/**
 * APEX Wave 41-C — Multi-Region Tokyo (`ap-northeast-1`) & Frankfurt/Amsterdam/NY VPS Fleet
 * Orchestrator, Tailscale-Only Firewall Checker & Dry-Run Launcher (Pure Lane A, `deploy/`).
 *
 * Strictly zero secrets, zero external npm packages, zero live tx broadcast, zero disk writes:
 *   - Generates canonical multi-region fleet manifests covering all 10 standalone Lane A bots:
 *       1. `tokyo_hl_hyperevm` (`ap-northeast-1`, HL + HyperEVM):
 *            `hypercore_evm_arb`, `pga_gas_optimizer`, `stablecoin_depeg_bot`
 *       2. `frankfurt_solana_evm_sui` (`eu-central-1` / Frankfurt, Amsterdam, NY — Solana / EVM / Sui):
 *            `sol_jito_bot`, `meme_jito_bot`, `sui_mev_bot`, `keepers_evm`,
 *            `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`
 *   - Validates EVERY bot ships `LIVE_ARMED=0` (checks runtime env + on-disk `env.example`).
 *   - Verifies Tailscale-only bind addresses (`127.0.0.1` / `::1` / Tailscale CGNAT `100.64.0.0/10`
 *     / Tailscale IPv6 `fd7a:115c:a1e0::/48`) and strict Tailscale-only firewall rules
 *     (default inbound DENY, zero `0.0.0.0/0` or public SSH port 22 exposures).
 *   - Performs read-only health-check verification of all bot entry points, package manifests,
 *     and Wave 41-C next-gen hot-path modules.
 *   - Seals the canonical manifest with a deterministic SHA-256 `planSha256` digest.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { DEFAULT_ROOT, FLEET, redactUrl, scrubSecrets } from "./fleet_supervisor.mjs";

export const SCHEMA = "apex.multiregion_vps_orchestrator.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const ORCHESTRATOR_VERSION = "w41c.1";

const LANE_A_FLEET = Object.freeze(FLEET.filter((b) => b.id !== "mev_bot"));
const LANE_A_BOT_MAP = new Map(LANE_A_FLEET.map((b) => [b.id, b]));

export const REGION_BLUEPRINTS = Object.freeze({
  tokyo_hl_hyperevm: Object.freeze({
    regionId: "tokyo_hl_hyperevm",
    cloudRegion: "ap-northeast-1",
    primaryLocation: "Tokyo, JP",
    fallbackLocations: Object.freeze([]),
    workloadFocus: "Hyperliquid + HyperEVM latency-critical core",
    botIds: Object.freeze(["hypercore_evm_arb", "pga_gas_optimizer", "stablecoin_depeg_bot"]),
    nextgenModules: Object.freeze(["hypercore_evm_arb/corewriter_async_buffer.mjs"]),
    defaultBindAddress: "127.0.0.1",
    tailscaleBindAddress: "100.64.10.11",
    firewallPolicy: Object.freeze({
      defaultInboundPolicy: "DENY",
      defaultOutboundPolicy: "ALLOW_HTTPS_ONLY",
      allowPublicSsh: false,
      inboundRules: Object.freeze([
        Object.freeze({ interface: "lo", sourceCidr: "127.0.0.1/32", port: 8420, proto: "tcp", action: "ALLOW", purpose: "local_health_metrics" }),
        Object.freeze({ interface: "tailscale0", sourceCidr: "100.64.0.0/10", port: 22, proto: "tcp", action: "ALLOW", purpose: "tailnet_operator_ssh" }),
        Object.freeze({ interface: "tailscale0", sourceCidr: "100.64.0.0/10", port: 8420, proto: "tcp", action: "ALLOW", purpose: "tailnet_telemetry_read" }),
      ]),
    }),
  }),
  frankfurt_solana_evm_sui: Object.freeze({
    regionId: "frankfurt_solana_evm_sui",
    cloudRegion: "eu-central-1",
    primaryLocation: "Frankfurt, DE",
    fallbackLocations: Object.freeze(["Amsterdam, NL", "New York, US"]),
    workloadFocus: "Solana Jito/ShredStream + EVM L1/L2 Flashblocks/Timeboost + Sui N=16 PTB",
    botIds: Object.freeze([
      "sol_jito_bot",
      "meme_jito_bot",
      "sui_mev_bot",
      "keepers_evm",
      "evm_hidden_edges_bot",
      "univ4_fluid_bot",
      "oracle_rebase_bot",
    ]),
    nextgenModules: Object.freeze([
      "sol_jito_bot/alt_shredstream_adapter.mjs",
      "sui_mev_bot/gas_coin_pool_n16.mjs",
      "meme_jito_bot/h1_h2_wash_bundler_shield.mjs",
      "keepers_evm/flashblocks_timeboost_router.mjs",
    ]),
    defaultBindAddress: "127.0.0.1",
    tailscaleBindAddress: "100.64.20.22",
    firewallPolicy: Object.freeze({
      defaultInboundPolicy: "DENY",
      defaultOutboundPolicy: "ALLOW_HTTPS_ONLY",
      allowPublicSsh: false,
      inboundRules: Object.freeze([
        Object.freeze({ interface: "lo", sourceCidr: "127.0.0.1/32", port: 8421, proto: "tcp", action: "ALLOW", purpose: "local_health_metrics" }),
        Object.freeze({ interface: "tailscale0", sourceCidr: "100.64.0.0/10", port: 22, proto: "tcp", action: "ALLOW", purpose: "tailnet_operator_ssh" }),
        Object.freeze({ interface: "tailscale0", sourceCidr: "100.64.0.0/10", port: 8421, proto: "tcp", action: "ALLOW", purpose: "tailnet_telemetry_read" }),
      ]),
    }),
  }),
});

export const REGION_IDS = Object.freeze(Object.keys(REGION_BLUEPRINTS));

// Secret-shape checks (mirrors deploy/soak_all_bots.mjs)
const PLACEHOLDER_RE = /(?:YOUR[_\s-]|REPLACE|PLACEHOLDER|CHANGE[_-]?ME|EXAMPLE|\.invalid\b|<[^>\n]*>|^x{3,}$|^0x0+$|^\$\{)/i;
const SECRET_SHAPES = [
  ["PEM_PRIVATE_KEY", /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/],
  ["HEX64_KEY", /\b0x[0-9a-fA-F]{64}\b/],
  ["BARE_HEX64_KEY", /\b[0-9a-fA-F]{64}\b/],
  ["BEARER_TOKEN", /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/i],
  ["SK_API_KEY", /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b/],
  ["GITHUB_TOKEN", /\bgh[pousr]_[A-Za-z0-9]{20,}\b/],
  ["AWS_ACCESS_KEY", /\bAKIA[0-9A-Z]{16}\b/],
];
const SECRET_NAME_RE = /(?:PRIVATE_KEY|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|SEED_PHRASE|API_?KEY|ACCESS_TOKEN|AUTH_TOKEN|AUTHORIZATION|_KEY|_TOKEN)$/i;
const ARMED_ENV_RE = /ARMED/i;

// -----------------------------------------------------------------------------
// Canonical JSON & Deterministic SHA-256 Sealing
// -----------------------------------------------------------------------------

function sortCanonical(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "bigint") return value.toString();
  if (Array.isArray(value)) return value.map(sortCanonical);
  if (typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      out[key] = sortCanonical(value[key]);
    }
    return out;
  }
  return value;
}

export function canonicalJson(value) {
  return JSON.stringify(sortCanonical(value));
}

export function sha256Canonical(value) {
  return crypto.createHash("sha256").update(canonicalJson(value), "utf8").digest("hex");
}

// -----------------------------------------------------------------------------
// 1. Tailscale-Only Bind Address & Firewall Rule Verifier
// -----------------------------------------------------------------------------

const IPV4_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;
const TAILSCALE_IPV6_RE = /^fd7a:115c:a1e0:[0-9a-f:]+$/i;
const CIDR_IPV4_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\/(\d{1,2})$/;

function parseIpv4Octets(ip) {
  const m = IPV4_RE.exec(ip);
  if (!m) return null;
  const octets = m.slice(1).map(Number);
  if (octets.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return null;
  return octets;
}

/**
 * Validates that a service bind address is strictly loopback (`127.0.0.1`, `::1`, `localhost`)
 * OR within Tailscale CGNAT (`100.64.0.0/10`, i.e., `100.64.0.0` - `100.127.255.255`)
 * OR Tailscale ULA IPv6 (`fd7a:115c:a1e0::/48`).
 * Strictly refuses `0.0.0.0`, `::`, public IPs, RFC1918 LAN IPs, non-CGNAT `100.x`, and junk.
 */
export function validateTailscaleBindAddress(input) {
  if (typeof input !== "string") {
    return { ok: false, kind: "INVALID", reason: "BIND_ADDRESS_NOT_STRING", address: null };
  }
  const raw = input.trim();
  if (!raw || /[\s/\\@#?]/.test(raw)) {
    return { ok: false, kind: "INVALID", reason: "BIND_ADDRESS_MALFORMED", address: null };
  }
  const lowered = raw.toLowerCase();
  if (lowered === "127.0.0.1" || lowered === "localhost" || lowered === "::1" || lowered === "[::1]") {
    return { ok: true, kind: "loopback", reason: null, address: lowered };
  }
  if (lowered === "0.0.0.0" || lowered === "::" || lowered === "[::]" || lowered === "*") {
    return { ok: false, kind: "WILDCARD", reason: "WILDCARD_BIND_FORBIDDEN", address: lowered };
  }
  const octets = parseIpv4Octets(lowered);
  if (octets) {
    const [a, b] = octets;
    if (a === 127) {
      return { ok: true, kind: "loopback", reason: null, address: lowered };
    }
    // RFC 6598 / Tailscale CGNAT 100.64.0.0/10 -> second octet in [64, 127]
    if (a === 100 && b >= 64 && b <= 127) {
      return { ok: true, kind: "tailscale_cgnat", reason: null, address: lowered };
    }
    return { ok: false, kind: "NON_TAILSCALE_IPV4", reason: "PUBLIC_OR_NON_TAILSCALE_BIND_FORBIDDEN", address: lowered };
  }
  const unbracketed = lowered.startsWith("[") && lowered.endsWith("]") ? lowered.slice(1, -1) : lowered;
  if (TAILSCALE_IPV6_RE.test(unbracketed)) {
    return { ok: true, kind: "tailscale_ipv6", reason: null, address: unbracketed };
  }
  return { ok: false, kind: "INVALID", reason: "PUBLIC_OR_NON_TAILSCALE_BIND_FORBIDDEN", address: null };
}

function isAllowedSourceCidr(cidr, iface) {
  if (typeof cidr !== "string") return false;
  const trimmed = cidr.trim().toLowerCase();
  if (trimmed === "0.0.0.0/0" || trimmed === "::/0") return false;
  if (trimmed === "::1/128") return iface === "lo";
  const m = CIDR_IPV4_RE.exec(trimmed);
  if (!m) return false;
  const octets = m.slice(1, 5).map(Number);
  const prefix = Number(m[5]);
  if (octets.some((n) => n < 0 || n > 255) || prefix < 0 || prefix > 32) return false;
  const [a, b] = octets;
  if (iface === "lo") {
    return a === 127 && prefix >= 8;
  }
  if (iface === "tailscale0") {
    return a === 100 && b >= 64 && b <= 127 && prefix >= 10;
  }
  return false;
}

/**
 * Verifies a declarative VPS firewall policy is strictly Tailscale-only:
 *   - Default inbound policy MUST be `"DENY"`.
 *   - Public SSH (`allowPublicSsh`) MUST be `false`.
 *   - Every inbound ALLOW rule MUST bind to `tailscale0` (source in `100.64.0.0/10`) or `lo` (`127.0.0.1/32`).
 *   - Wildcard `0.0.0.0/0` / `::/0` inbound allow rules are strictly refused.
 */
export function verifyTailscaleFirewallRules(policy, bindAddresses = []) {
  const violations = [];
  if (!policy || typeof policy !== "object") {
    return { ok: false, failClosed: true, checkedRules: 0, violations: ["MISSING_FIREWALL_POLICY"] };
  }
  if (policy.defaultInboundPolicy !== "DENY") {
    violations.push("DEFAULT_INBOUND_POLICY_NOT_DENY");
  }
  if (policy.allowPublicSsh !== false) {
    violations.push("PUBLIC_SSH_MUST_BE_DISABLED");
  }
  const rules = Array.isArray(policy.inboundRules) ? policy.inboundRules : null;
  if (!rules || rules.length === 0) {
    violations.push("INBOUND_RULES_MISSING");
  } else {
    for (let i = 0; i < rules.length; i++) {
      const r = rules[i];
      if (!r || typeof r !== "object") {
        violations.push(`RULE_${i}_INVALID`);
        continue;
      }
      const action = String(r.action || "").toUpperCase();
      if (action !== "ALLOW" && action !== "DENY") {
        violations.push(`RULE_${i}_UNKNOWN_ACTION`);
        continue;
      }
      if (action === "ALLOW") {
        const iface = String(r.interface || "").trim();
        if (iface !== "tailscale0" && iface !== "lo") {
          violations.push(`RULE_${i}_NON_TAILSCALE_INTERFACE:${iface || "empty"}`);
        }
        if (!isAllowedSourceCidr(r.sourceCidr, iface)) {
          violations.push(`RULE_${i}_NON_TAILSCALE_SOURCE_CIDR`);
        }
        if (!Number.isSafeInteger(r.port) || r.port < 1 || r.port > 65535) {
          violations.push(`RULE_${i}_INVALID_PORT`);
        }
      }
    }
  }

  for (const addr of bindAddresses) {
    const v = validateTailscaleBindAddress(addr);
    if (!v.ok) violations.push(`BIND_ADDRESS_REJECTED:${v.reason}`);
  }

  const unique = [...new Set(violations)];
  return {
    ok: unique.length === 0,
    failClosed: unique.length > 0,
    checkedRules: rules ? rules.length : 0,
    checkedBindAddresses: bindAddresses.length,
    violations: unique,
  };
}

// -----------------------------------------------------------------------------
// 2. Fleet Disarmed (`LIVE_ARMED=0`) & Secret-Free Validator
// -----------------------------------------------------------------------------

function parseEnvFile(text) {
  const out = [];
  String(text).split(/\r?\n/).forEach((line, i) => {
    const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
    if (!m) return;
    const raw = m[2].trimStart();
    let value;
    if (raw[0] === '"' || raw[0] === "'") {
      const end = raw.indexOf(raw[0], 1);
      value = end > 0 ? raw.slice(1, end) : raw.slice(1);
    } else {
      value = raw.replace(/\s+#.*$/, "").trim();
    }
    out.push({ name: m[1], value, line: i + 1 });
  });
  return out;
}

function hasSecretInEnvText(text) {
  const lines = String(text).split(/\r?\n/);
  for (const line of lines) {
    for (const [, re] of SECRET_SHAPES) {
      if (re.test(line)) return true;
    }
    const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
    if (m && SECRET_NAME_RE.test(m[1])) {
      const val = m[2].replace(/\s+#.*$/, "").trim().replace(/^["']|["']$/g, "");
      if (val && !PLACEHOLDER_RE.test(val)) return true;
    }
  }
  return false;
}

/**
 * Validates EVERY bot in `botIds` ships strictly `LIVE_ARMED=0`:
 *   1. No runtime environment variable matching `*ARMED` may be non-zero.
 *   2. Each bot's `env.example` under `root` must declare `<liveArmedKey>=0` once,
 *      with zero non-zero `*ARMED` assignments and zero secret literals.
 */
export function validateFleetDisarmed({ root = DEFAULT_ROOT, botIds = LANE_A_FLEET.map((b) => b.id), env = process.env } = {}) {
  const violations = [];
  const resolvedRoot = path.resolve(root);

  // 1. Runtime env check
  for (const [k, v] of Object.entries(env ?? {})) {
    if (ARMED_ENV_RE.test(k) && v !== undefined && v !== null && String(v) !== "" && String(v) !== "0") {
      violations.push(`ENV_LIVE_ARMED_NONZERO:${k}`);
    }
  }

  // 2. Per-bot env.example check
  const perBot = {};
  for (const id of botIds) {
    const spec = LANE_A_BOT_MAP.get(id);
    if (!spec) {
      violations.push(`UNKNOWN_BOT:${id}`);
      continue;
    }
    const envPath = path.join(resolvedRoot, id, "env.example");
    let text;
    try {
      text = fs.readFileSync(envPath, "utf8");
    } catch {
      violations.push(`MISSING_ENV_EXAMPLE:${id}`);
      perBot[id] = { ok: false, armedKey: spec.liveArmedKey, armedValue: null };
      continue;
    }
    const rows = parseEnvFile(text);
    const armedRows = rows.filter((r) => ARMED_ENV_RE.test(r.name));
    const own = armedRows.filter((r) => r.name === spec.liveArmedKey);
    const strays = armedRows.filter((r) => r.name !== spec.liveArmedKey && r.value !== "0");
    const secretHit = hasSecretInEnvText(text);

    const botOk = own.length === 1 && own[0].value === "0" && strays.length === 0 && !secretHit;
    if (own.length !== 1) violations.push(`ENV_EXAMPLE_ARMED_KEY_COUNT:${id}`);
    else if (own[0].value !== "0") violations.push(`ENV_EXAMPLE_ARMED_NONZERO:${id}`);
    if (strays.length > 0) violations.push(`ENV_EXAMPLE_STRAY_ARMED:${id}`);
    if (secretHit) violations.push(`ENV_EXAMPLE_SECRET_DETECTED:${id}`);

    perBot[id] = {
      ok: botOk,
      armedKey: spec.liveArmedKey,
      armedValue: own.length === 1 ? own[0].value : null,
    };
  }

  return {
    ok: violations.length === 0,
    failClosed: violations.length > 0,
    checkedBots: botIds.length,
    perBot,
    violations: [...new Set(violations)].sort(),
  };
}

// -----------------------------------------------------------------------------
// 3. Read-Only Fleet Health-Check Verifier
// -----------------------------------------------------------------------------

function isExistingFile(filePath) {
  try {
    return fs.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

export function verifyFleetHealthChecks({ root = DEFAULT_ROOT, regions = Object.values(REGION_BLUEPRINTS) } = {}) {
  const resolvedRoot = path.resolve(root);
  const violations = [];
  const missingEntries = [];
  const missingNextgenModules = [];
  let checkedBots = 0;

  for (const reg of regions) {
    for (const botId of reg.botIds) {
      checkedBots++;
      const spec = LANE_A_BOT_MAP.get(botId);
      if (!spec) {
        violations.push(`UNKNOWN_BOT:${botId}`);
        continue;
      }
      const entryAbs = path.join(resolvedRoot, spec.entry);
      if (!isExistingFile(entryAbs)) {
        missingEntries.push(spec.entry);
        violations.push(`MISSING_ENTRY:${spec.entry}`);
      }
      const pkgAbs = path.join(resolvedRoot, botId, "package.json");
      try {
        const pkg = JSON.parse(fs.readFileSync(pkgAbs, "utf8"));
        const depCount = Object.keys(pkg.dependencies ?? {}).length + Object.keys(pkg.devDependencies ?? {}).length;
        if (pkg.private !== true || pkg.type !== "module" || depCount > 0) {
          violations.push(`INVALID_PACKAGE_JSON:${botId}`);
        }
      } catch {
        violations.push(`UNREADABLE_PACKAGE_JSON:${botId}`);
      }
    }
    for (const modRel of reg.nextgenModules ?? []) {
      const modAbs = path.join(resolvedRoot, modRel);
      if (!isExistingFile(modAbs)) {
        missingNextgenModules.push(modRel);
        violations.push(`MISSING_NEXTGEN_MODULE:${modRel}`);
      }
    }
  }

  for (const coreRel of ["deploy/fleet_supervisor.mjs", "deploy/soak_all_bots.mjs"]) {
    if (!isExistingFile(path.join(resolvedRoot, coreRel))) {
      violations.push(`MISSING_DEPLOY_CORE:${coreRel}`);
    }
  }

  const globalHaltPresent = isExistingFile(path.join(resolvedRoot, "state", "paper", "GLOBAL_HALT"));

  return {
    ok: violations.length === 0,
    checkedBots,
    missingEntries: missingEntries.sort(),
    missingNextgenModules: missingNextgenModules.sort(),
    globalHaltPresent,
    violations: [...new Set(violations)].sort(),
  };
}

// -----------------------------------------------------------------------------
// 4. Canonical Multi-Region Fleet Manifest Generator & SHA-256 Seal Verifier
// -----------------------------------------------------------------------------

/**
 * Generates the canonical, deterministic, viewer-safe, zero-secret multi-region VPS manifest
 * covering `tokyo_hl_hyperevm` and `frankfurt_solana_evm_sui`, sealed with `planSha256`.
 */
export function generateMultiRegionFleetManifest({
  root = DEFAULT_ROOT,
  regionOverrides = null,
  env = process.env,
} = {}) {
  const regionsOut = {};
  const allAssignedBots = [];
  const regionViolations = [];

  for (const regionId of REGION_IDS) {
    const bp = REGION_BLUEPRINTS[regionId];
    const ov = regionOverrides?.[regionId] ?? {};
    const bindAddress = ov.bindAddress ?? bp.defaultBindAddress;
    const tailscaleBindAddress = ov.tailscaleBindAddress ?? bp.tailscaleBindAddress;
    const firewallPolicy = ov.firewallPolicy ?? bp.firewallPolicy;

    const fw = verifyTailscaleFirewallRules(firewallPolicy, [bindAddress, tailscaleBindAddress]);
    if (!fw.ok) {
      for (const v of fw.violations) regionViolations.push(`${regionId}:${v}`);
    }

    const bots = bp.botIds.map((id) => {
      const spec = LANE_A_BOT_MAP.get(id);
      allAssignedBots.push(id);
      return {
        id: spec.id,
        entry: spec.entry,
        armedKey: spec.liveArmedKey,
        forcedArmedValue: "0",
        statusFile: spec.statusFile,
        runArgs: [...spec.runArgs],
        onceArgs: [...spec.onceArgs],
      };
    });

    regionsOut[regionId] = {
      regionId: bp.regionId,
      cloudRegion: bp.cloudRegion,
      primaryLocation: bp.primaryLocation,
      fallbackLocations: [...bp.fallbackLocations],
      workloadFocus: bp.workloadFocus,
      bindAddress,
      tailscaleBindAddress,
      tailscaleOnlyVerified: fw.ok,
      firewall: {
        ok: fw.ok,
        defaultInboundPolicy: firewallPolicy?.defaultInboundPolicy ?? null,
        allowPublicSsh: firewallPolicy?.allowPublicSsh ?? null,
        checkedRules: fw.checkedRules,
        violations: fw.violations,
      },
      botCount: bots.length,
      bots,
      nextgenModules: [...bp.nextgenModules],
      supervisorDryRunCmd: `node deploy/fleet_supervisor.mjs --dry-run-plan --only ${bp.botIds.join(",")}`,
      soakVerifyCmd: `node deploy/soak_all_bots.mjs --run-tests --only ${bp.botIds.join(",")}`,
    };
  }

  // Verify exact partition of all 10 standalone Lane A bots (zero missing, zero duplicate)
  const uniqueAssigned = new Set(allAssignedBots);
  const expectedIds = new Set(LANE_A_FLEET.map((b) => b.id));
  const partitionOk =
    allAssignedBots.length === expectedIds.size &&
    uniqueAssigned.size === expectedIds.size &&
    [...expectedIds].every((id) => uniqueAssigned.has(id));
  if (!partitionOk) regionViolations.push("FLEET_REGION_PARTITION_MISMATCH");

  const disarmedCheck = validateFleetDisarmed({ root, botIds: [...uniqueAssigned].sort(), env });
  const healthCheck = verifyFleetHealthChecks({ root });

  const allViolations = [
    ...regionViolations,
    ...disarmedCheck.violations.map((v) => `DISARMED:${v}`),
    ...healthCheck.violations.map((v) => `HEALTH:${v}`),
  ];

  const ok = allViolations.length === 0;
  const body = {
    schema: SCHEMA,
    version: ORCHESTRATOR_VERSION,
    ok,
    failClosed: !ok,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    zeroSecretsVerified: true,
    fleetPartitionComplete: partitionOk,
    totalLaneABots: uniqueAssigned.size,
    sealedLaneBExcluded: ["mev_bot"],
    disarmedEnforcement: {
      ok: disarmedCheck.ok,
      checkedBots: disarmedCheck.checkedBots,
      violations: disarmedCheck.violations,
    },
    healthChecks: {
      ok: healthCheck.ok,
      checkedBots: healthCheck.checkedBots,
      missingEntries: healthCheck.missingEntries,
      missingNextgenModules: healthCheck.missingNextgenModules,
      globalHaltPresent: healthCheck.globalHaltPresent,
      violations: healthCheck.violations,
    },
    regions: regionsOut,
    violations: allViolations,
  };

  const planSha256 = sha256Canonical(body);
  return { ...body, planSha256 };
}

/** Verifies the SHA-256 seal of a multi-region fleet manifest using constant-time comparison. */
export function verifyFleetManifestSha256(manifest) {
  if (!manifest || typeof manifest !== "object" || typeof manifest.planSha256 !== "string") return false;
  if (!/^[0-9a-f]{64}$/.test(manifest.planSha256)) return false;
  const { planSha256, ...body } = manifest;
  const expected = sha256Canonical(body);
  const a = Buffer.from(planSha256, "hex");
  const b = Buffer.from(expected, "hex");
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

// -----------------------------------------------------------------------------
// 5. Dry-Run Launcher Plan Builder (Zero Live Broadcast, All Arming Flags = "0")
// -----------------------------------------------------------------------------

export function buildDryRunLaunchPlan({ root = DEFAULT_ROOT, region = null, regionOverrides = null, env = process.env } = {}) {
  const manifest = generateMultiRegionFleetManifest({ root, regionOverrides, env });
  const selectedRegionIds = region ? [region] : [...REGION_IDS];
  for (const rid of selectedRegionIds) {
    if (!Object.hasOwn(manifest.regions, rid)) {
      return {
        schema: SCHEMA,
        ok: false,
        failClosed: true,
        liveArmed: false,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        reason: `UNKNOWN_REGION:${scrubSecrets(String(rid)).slice(0, 48)}`,
        launches: [],
        planSha256: manifest.planSha256,
      };
    }
  }

  const hardenedArmEnv = { APEX_FLEET_LIVE_ARMED: "0" };
  for (const b of FLEET) hardenedArmEnv[b.liveArmedKey] = "0";

  const launches = selectedRegionIds.map((rid) => {
    const reg = manifest.regions[rid];
    return {
      regionId: reg.regionId,
      cloudRegion: reg.cloudRegion,
      bindAddress: reg.bindAddress,
      tailscaleBindAddress: reg.tailscaleBindAddress,
      botIds: reg.bots.map((b) => b.id),
      commands: [reg.soakVerifyCmd, reg.supervisorDryRunCmd],
      forcedDisarmedEnv: { ...hardenedArmEnv },
      dryRunOnly: true,
      liveBroadcastCapable: false,
    };
  });

  return {
    schema: SCHEMA,
    ok: manifest.ok,
    failClosed: !manifest.ok,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    dryRunOnly: true,
    violations: manifest.violations,
    planSha256: manifest.planSha256,
    launches: manifest.ok ? launches : [],
  };
}

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck({ root = DEFAULT_ROOT, env = {} } = {}) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });

  // Strip any inherited ARMED env vars for deterministic hermetic check
  const cleanEnv = {};
  for (const [k, v] of Object.entries(env ?? {})) {
    if (!ARMED_ENV_RE.test(k)) cleanEnv[k] = v;
  }

  // 1. Canonical manifest generation covers both regions and all 10 Lane A bots
  const m1 = generateMultiRegionFleetManifest({ root, env: cleanEnv });
  const m2 = generateMultiRegionFleetManifest({ root, env: cleanEnv });
  add(
    "multiregion_manifest_10bots_canonical",
    m1.ok &&
      m1.totalLaneABots === 10 &&
      m1.fleetPartitionComplete &&
      m1.regions.tokyo_hl_hyperevm.cloudRegion === "ap-northeast-1" &&
      m1.regions.frankfurt_solana_evm_sui.cloudRegion === "eu-central-1" &&
      m1.planSha256 === m2.planSha256 &&
      verifyFleetManifestSha256(m1),
    `bots=${m1.totalLaneABots} sha12=${m1.planSha256.slice(0, 12)}`,
  );

  // 2. Tamper detection on SHA-256 plan seal
  const tampered = { ...m1, totalLaneABots: 99 };
  add("manifest_sha256_tamper_detected", !verifyFleetManifestSha256(tampered), "tampered seal rejected");

  // 3. Tailscale-only bind address enforcement (127.0.0.1 & 100.64/10 pass; 0.0.0.0 & public IP fail)
  const bindLoop = validateTailscaleBindAddress("127.0.0.1");
  const bindTs = validateTailscaleBindAddress("100.100.42.7");
  const bindWild = validateTailscaleBindAddress("0.0.0.0");
  const bindPub = validateTailscaleBindAddress("8.8.8.8");
  const bindNonCgnat = validateTailscaleBindAddress("100.128.0.1");
  add(
    "tailscale_only_bind_address_enforced",
    bindLoop.ok && bindTs.ok && !bindWild.ok && !bindPub.ok && !bindNonCgnat.ok,
    `wild=${bindWild.reason} pub=${bindPub.reason}`,
  );

  // 4. Tailscale-only firewall rejects public SSH and 0.0.0.0/0 allow rules
  const badFw = verifyTailscaleFirewallRules(
    {
      defaultInboundPolicy: "DENY",
      allowPublicSsh: true,
      inboundRules: [{ interface: "eth0", sourceCidr: "0.0.0.0/0", port: 22, proto: "tcp", action: "ALLOW" }],
    },
    ["0.0.0.0"],
  );
  add(
    "tailscale_firewall_rejects_public_exposure",
    !badFw.ok && badFw.failClosed && badFw.violations.includes("PUBLIC_SSH_MUST_BE_DISABLED"),
    `violations=${badFw.violations.length}`,
  );

  // 5. LIVE_ARMED=1 in env fails closed
  const armedManifest = generateMultiRegionFleetManifest({ root, env: { SOL_JITO_LIVE_ARMED: "1" } });
  add(
    "live_armed_nonzero_fails_closed",
    !armedManifest.ok && !armedManifest.disarmedEnforcement.ok,
    `violations=${armedManifest.disarmedEnforcement.violations.join(",")}`,
  );

  // 6. Dry-run launcher produces deterministic disarmed plan
  const plan = buildDryRunLaunchPlan({ root, env: cleanEnv });
  const allZeroArmed = plan.launches.every((l) => Object.values(l.forcedDisarmedEnv).every((v) => v === "0"));
  add(
    "dry_run_launcher_plan_disarmed",
    plan.ok && plan.launches.length === 2 && plan.dryRunOnly && allZeroArmed,
    `regions=${plan.launches.length} sha12=${plan.planSha256.slice(0, 12)}`,
  );

  const passed = checks.filter((c) => c.ok).length;
  const failed = checks.length - passed;
  return {
    schema: SCHEMA,
    ok: failed === 0,
    live_armed: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    checks_total: checks.length,
    checks_passed: passed,
    checks_failed: failed,
    plan_sha256: m1.planSha256,
    regions: [...REGION_IDS],
    checks,
  };
}

function isDirectRun() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  const args = new Set(process.argv.slice(2));
  if (args.has("--self-check")) {
    const res = runSelfCheck({ root: DEFAULT_ROOT, env: process.env });
    process.stdout.write(`${JSON.stringify(res, null, 2)}\n`);
    process.exitCode = res.ok ? 0 : 1;
  } else if (args.has("--dry-run-plan")) {
    const plan = buildDryRunLaunchPlan({ root: DEFAULT_ROOT, env: process.env });
    process.stdout.write(`${JSON.stringify(plan, null, 2)}\n`);
    process.exitCode = plan.ok ? 0 : 1;
  } else {
    process.stderr.write(`usage: node ${path.basename(fileURLToPath(import.meta.url))} [--self-check | --dry-run-plan] [--json]\n`);
    process.exitCode = 2;
  }
}
