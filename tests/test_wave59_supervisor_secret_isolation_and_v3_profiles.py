"""Wave 59 PR-B1 (Lane B): per-bot secret isolation in deploy/fleet_supervisor.mjs, the meme_jito_bot gas-floor watchdog, the opt-in
HyperEVM v3 / RedStone Atom OEV profiles and the Python `runtime` image's umask-077 fix.

Offline, zero real keys (every secret-shaped fixture is assembled at runtime), zero orders; anything armed lives in a temp root with stub
entry points. Every bot id, arming key and env name is read from the code that owns it, never retyped where the code can say it:
  1. buildChildEnv hands each bot only its own secrets: the exact matrix over a synthetic host env (Solana / Sui / Telegram never reach an
     EVM bot, EVM / Sui / Telegram never reach a Solana bot, the read-only pga_gas_optimizer / hypercore_evm_arb get no secret at all), and
     a source scan proving every secret or endpoint variable each bot's own code (and env.example) reads still reaches that bot.
  2. meme_jito_bot keeps `statusFile: null` (no mtime deadman) and gains its SOL 0.5 gas-floor watchdog through `gasStatusFile`.
  3. `--profile all` (and every older profile) is unchanged at eleven bots; `tokyo-v3` / `tokyo-atom` resolve the three v3 bots disarmed;
     mev_bot + mev_bot_v3 is refused; a v3 bot is armed only with BOTH of its arming keys at exactly "1".
  4. The disarmed Atom solver's exit 0 is IDLE_DISARMED (not a crash loop) and the compose healthcheck accepts it.
  5. deploy/Dockerfile `runtime` opens the code with `chmod -R a+rX` before `USER apex`; compose documents the profiles with the master
     switch pinned; the change set is pure Lane B and the sealed launch kit is untouched.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "deploy" / "fleet_supervisor.mjs"
COMPOSE = ROOT / "deploy" / "compose.yml"
DOCKERFILE = ROOT / "deploy" / "Dockerfile"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

V3_IDS = ("mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom")
TOKYO_V3 = {"mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
            "oracle_rebase_bot", "pga_gas_optimizer", "stablecoin_depeg_bot", "hypercore_evm_arb"}


def _fleet_ids() -> list[str]:
    ids = re.findall(r'botSpec\(\{ id: "([a-z0-9_]+)"', SUPERVISOR.read_text(encoding="utf-8"))
    assert len(ids) == 11
    return ids


def _node_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED") and not k.upper().startswith("APEX_FLEET_")}
    return {**env, **(extra or {})}


def _harness(tmp_path: Path, name: str, code: str, *args: str, timeout: int = 240) -> dict[str, Any]:
    script = tmp_path / name
    script.write_text(JS_PRELUDE + code, encoding="utf-8")
    r = subprocess.run([NODE, str(script), str(ROOT), *args], capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                       env=_node_env())
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def _plan(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([NODE, str(SUPERVISOR), "--dry-run-plan", "--root", str(ROOT), *args], capture_output=True, text=True,
                          encoding="utf-8", timeout=60, env=_node_env(env))


# Shared JS: the supervisor module, a clean env and the synthetic host secrets (joined at runtime: no literal key, token or private RPC).
JS_PRELUDE = r"""
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFile } from "node:child_process";
import { pathToFileURL } from "node:url";

const ROOT = path.resolve(process.argv[2]);
const fleet = await import(pathToFileURL(path.join(ROOT, "deploy", "fleet_supervisor.mjs")).href);
const j = (...p) => p.join("");
const hex = (b) => j("0x", b.repeat(32));
const tok = (p, c, n = 24) => j(p, c.repeat(n));
const SECRETS = Object.freeze({
  APEX_OPERATOR_KEY: hex("a1"), APEX_SEARCHER_KEY: hex("a2"), APEX_DEPLOYER_KEY: hex("a3"), APEX_PRIVATE_KEY: hex("a4"),
  APEX_OPERATOR_PRIVATE_KEY_FILE: "/etc/apex/keys/operator.hex", APEX_FELIX_KEEPER_KEY: hex("a5"),
  APEX_ATOM_SOLVER_KEY: hex("a6"), APEX_ATOM_API_KEY: tok("atom", "Q"),
  APEX_HYPEREVM_RPC_URL: j("https://", "hyperliquid-mainnet.example.invalid/v2/", "K".repeat(24)),
  APEX_SUI_PRIVATE_KEY: j("suipriv", "key1", "q".repeat(52)), APEX_SUI_PRIVATE_KEY_FILE: "/etc/apex/keys/sui.key",
  APEX_SUI_RPC_URLS: j("https://", "sui", ":", "pw".repeat(8), "@sui.example.invalid/"),
  APEX_SOL_PRIVATE_KEY: j("[", Array(64).fill("7").join(","), "]"), APEX_SOL_KEYPAIR_FILE: "/etc/apex/keys/sol.json",
  JITO_AUTH_KEYPAIR: j("[", Array(64).fill("9").join(","), "]"), HELIUS_API_KEY: tok("hel", "H"), TRITON_API_TOKEN: tok("tri", "R"),
  SOL_JITO_AUTH_UUID: j("5a1e0000-", "1111-2222-3333-", "444455556666"), SOL_JITO_JUPITER_API_KEY: tok("jup", "J"),
  SOL_RPC_PRIMARY_URL: j("https://", "mainnet.helius-rpc.example.invalid/?api-key=", "0123456789abcdef"),
  MEME_JITO_AUTH_UUID: j("3e3e0000-", "1111-2222-3333-", "444455556666"), MEME_JITO_SWAP_API_KEY: tok("swp", "S"),
  MEME_JITO_RPC_URLS: j("https://", "meme.rpcpool.example.invalid/", "0a1b2c3d-0000-1111-2222-333344445555"),
  KEEPER_PRIVATE_KEY_FILE: "/etc/apex/keys/keeper.hex", KEEPER_RELAY_AUTH_KEY_FILE: "/etc/apex/keys/keeper_relay.hex",
  KEEPER_ETH_RPC_URLS: j("https://", "eth-mainnet.example.invalid/v2/", "Z".repeat(24)),
  HIDDEN_EDGES_PRIVATE_KEY: hex("b1"), HIDDEN_EDGES_RPC_URLS: j("https://", "base.example.invalid/v3/", "0123456789abcdef".repeat(2)),
  UNIV4_FLUID_PRIVATE_KEY_FILE: "/etc/apex/keys/univ4.hex", ORACLE_REBASE_RELAY_AUTH_KEY: hex("b2"),
  ORACLE_LAG_WS_URL: j("wss://", "lazer.example.invalid/v1/stream?ACCESS_TOKEN=", "0123456789abcdef"),
  STABLE_DEPEG_PRIVATE_KEY_FILE: "/etc/apex/keys/depeg.hex",
  APEX_EVM_OPERATOR_PRIVATE_KEY_FILE: "/etc/apex/keys/evm_operator.hex", APEX_EVM_RELAY_AUTH_KEY: hex("b3"),
  FLASHBOTS_SIGNER_KEY: hex("b4"), FLASHBOTS_AUTH_KEY: hex("b5"),
  PGA_RPC_URLS_1: j("https://", "pga.quiknode.example.invalid/", "T".repeat(24), "/"),
  PGA_WS_URLS_999: j("wss://", "pga-ws.example.invalid/ws/v3/", "0123456789abcdef".repeat(2)),
  HYPERCORE_ARB_WS_URLS: j("wss://", "hc", ":", "pw".repeat(8), "@hyperevm.example.invalid/ws"),
  APEX_TELEGRAM_BOT_TOKEN: j("123456", ":", "A".repeat(30)), TELEGRAM_BOT_TOKEN: j("654321", ":", "B".repeat(30)),
  APEX_TELEGRAM_OWNER_CHAT_ID: "424242",
  APEX_ALERT_URL: j("https://", "hooks.example.invalid/services/T0/B0/", "X".repeat(24)),
  GITHUB_TOKEN: j("gh", "p_", "G".repeat(36)), APEX_NOTE: hex("c1"),
});
const PUBLIC = Object.freeze({
  NODE_ENV: "production", PGA_CHAINS: "999,1", KEEPER_POLL_MS: "3000", APEX_FLEET_HOST_ID: "tokyo-1",
  HYPERCORE_ARB_RPC_URLS: j("https://", "rpc.hyperliquid.xyz/evm"), JITO_BLOCK_ENGINE_URL: j("https://", "mainnet.block-engine.jito.wtf"),
  APEX_TREASURY_ADDRESS: j("0x", "12".repeat(20)), APEX_EXECUTOR_V3_ADDRESS_1: j("0x", "34".repeat(20)),
});
const cleanEnv = (extra = {}) => {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (!/ARMED$/i.test(k) && !/^APEX_FLEET_/i.test(k) && !fleet.isSecretEnvName(k)) env[k] = v;
  }
  return { ...env, ...extra };
};
const FAST = { tickMs: 25, gracefulStopMs: 1200, crashWindowMs: 3600000, maxCrashesInWindow: 100, backoffBaseMs: 40, backoffMaxMs: 160,
  stableRunMs: 600000, heartbeatStaleMs: 600000, heartbeatGraceMs: 300, statusIntervalMs: 40, eventsMaxBytes: 1048576, eventsKeep: 2,
  onceTimeoutMs: 15000 };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, what, timeout = 20000) {
  const end = Date.now() + timeout;
  for (;;) {
    let v = null;
    try { v = await fn(); } catch { v = null; }
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(25);
  }
}
const readEvents = (cfg) => (fs.existsSync(cfg.paths.events)
  ? fs.readFileSync(cfg.paths.events, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : []);
const getHealth = (port) => new Promise((resolve, reject) => {
  http.get({ host: "127.0.0.1", port, path: "/health" }, (res) => {
    let b = "";
    res.setEncoding("utf8");
    res.on("data", (c) => { b += c; });
    res.on("end", () => resolve({ status: res.statusCode, body: JSON.parse(b) }));
  }).on("error", reject);
});
const runHealthcheck = (hcCode, cwd, port) => new Promise((resolve) => {
  execFile(process.execPath, ["-e", hcCode], { cwd, timeout: 30000, env: { ...process.env, APEX_FLEET_METRICS_PORT: String(port) } },
    (err, stdout) => resolve({ code: err ? (typeof err.code === "number" ? err.code : 1) : 0, out: String(stdout).trim() }));
});
const tmpRoot = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-w59-${tag}-`));
const rmTree = (d) => { try { fs.rmSync(d, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }); } catch {} };
"""


# ================================================================================== 1. per-bot secret isolation
EVM_SHARED = {"APEX_EVM_OPERATOR_PRIVATE_KEY_FILE", "APEX_EVM_RELAY_AUTH_KEY", "FLASHBOTS_SIGNER_KEY", "FLASHBOTS_AUTH_KEY"}
SOL_SHARED = {"APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE", "JITO_AUTH_KEYPAIR", "HELIUS_API_KEY", "TRITON_API_TOKEN"}
HYPEREVM_OPERATOR = {"APEX_OPERATOR_KEY", "APEX_SEARCHER_KEY", "APEX_DEPLOYER_KEY", "APEX_PRIVATE_KEY", "APEX_OPERATOR_PRIVATE_KEY_FILE"}
EXPECTED_SECRETS = {
    "mev_bot": HYPEREVM_OPERATOR | {"APEX_HYPEREVM_RPC_URL"},
    "mev_bot_v3": HYPEREVM_OPERATOR | {"APEX_HYPEREVM_RPC_URL"},
    "mev_bot_felix_v3": {"APEX_FELIX_KEEPER_KEY", "APEX_HYPEREVM_RPC_URL"},
    "mev_bot_atom": {"APEX_ATOM_SOLVER_KEY", "APEX_ATOM_API_KEY", "APEX_PRIVATE_KEY", "APEX_OPERATOR_PRIVATE_KEY_FILE", "APEX_HYPEREVM_RPC_URL"},
    "sui_mev_bot": {"APEX_SUI_PRIVATE_KEY", "APEX_SUI_PRIVATE_KEY_FILE", "APEX_SUI_RPC_URLS"},
    "keepers_evm": EVM_SHARED | {"KEEPER_PRIVATE_KEY_FILE", "KEEPER_RELAY_AUTH_KEY_FILE", "KEEPER_ETH_RPC_URLS"},
    "evm_hidden_edges_bot": EVM_SHARED | {"HIDDEN_EDGES_PRIVATE_KEY", "HIDDEN_EDGES_RPC_URLS"},
    "univ4_fluid_bot": EVM_SHARED | {"UNIV4_FLUID_PRIVATE_KEY_FILE"},
    "oracle_rebase_bot": EVM_SHARED | {"ORACLE_REBASE_RELAY_AUTH_KEY", "ORACLE_LAG_WS_URL"},
    "stablecoin_depeg_bot": EVM_SHARED | {"STABLE_DEPEG_PRIVATE_KEY_FILE"},
    "pga_gas_optimizer": {"PGA_RPC_URLS_1", "PGA_WS_URLS_999"},           # its own credentialed endpoints only: no key, no token
    "hypercore_evm_arb": {"HYPERCORE_ARB_WS_URLS"},
    "sol_jito_bot": SOL_SHARED | {"SOL_JITO_AUTH_UUID", "SOL_JITO_JUPITER_API_KEY", "SOL_RPC_PRIMARY_URL"},
    "meme_jito_bot": SOL_SHARED | {"MEME_JITO_AUTH_UUID", "MEME_JITO_SWAP_API_KEY", "MEME_JITO_RPC_URLS"},
}
NEVER = {"APEX_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID", "APEX_ALERT_URL", "GITHUB_TOKEN", "APEX_NOTE"}
EVM_BOTS = ("keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot")
MEV_FAMILY = ("mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom")

ISOLATION_HARNESS = r"""
const host = { ...PUBLIC, ...SECRETS };
const out = { bots: {}, legacy: {}, plan: {}, classify: {} };
for (const spec of [...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET]) {
  const child = fleet.buildChildEnv(host, spec, { fleetLiveArmed: false });
  out.bots[spec.id] = {
    secrets: Object.keys(SECRETS).filter((k) => Object.hasOwn(child, k)).sort(),
    values_intact: Object.keys(SECRETS).filter((k) => Object.hasOwn(child, k)).every((k) => child[k] === SECRETS[k]),
    public_intact: Object.entries(PUBLIC).every(([k, v]) => child[k] === v),
    armed_values: [...new Set(Object.entries(child).filter(([k]) => /ARMED$/i.test(k)).map(([, v]) => v))],
    allowed_secret_patterns: spec.allowedSecretPatterns.length,
  };
}
const names = (env) => Object.keys(SECRETS).filter((k) => Object.hasOwn(env, k)).sort();
out.legacy.null_spec = names(fleet.buildChildEnv(host, null));
out.legacy.unknown_id = names(fleet.buildChildEnv(host, { id: "alpha", liveArmedKey: "ALPHA_LIVE_ARMED", stateDir: "/x/alpha" }));
out.legacy.production_id_plain_object = names(fleet.buildChildEnv(host, { id: "pga_gas_optimizer", liveArmedKey: "PGA_LIVE_ARMED" }));
for (const profile of ["all", "tokyo-v3"]) {
  const plan = fleet.buildPlan(fleet.resolveConfig({ root: ROOT, profile }), host);
  const text = JSON.stringify(plan);
  out.plan[profile] = {
    leaked_values: Object.entries(SECRETS).filter(([, v]) => v.length >= 8 && text.includes(v)).map(([k]) => k),
    isolation: Object.fromEntries(plan.bots.map((b) => [b.id, b.env_isolation])),
  };
}
const v = fleet.isSecretEnvValue;
out.classify = {
  public_rpc: v("https://rpc.hyperliquid.xyz/evm"), public_jito: v("https://mainnet.block-engine.jito.wtf/api/v1/bundles"),
  path_key: v(SECRETS.KEEPER_ETH_RPC_URLS), query_key: v(SECRETS.SOL_RPC_PRIMARY_URL), userinfo: v(SECRETS.APEX_SUI_RPC_URLS),
  list_second_private: v(j("https://", "rpc.hyperliquid.xyz/evm,", SECRETS.KEEPER_ETH_RPC_URLS)), hex: v(SECRETS.APEX_NOTE),
  keypair: v(SECRETS.APEX_SOL_PRIVATE_KEY), address: v(PUBLIC.APEX_TREASURY_ADDRESS), number: v("3000"), empty: v(""),
  mnemonic: v(Array(12).fill("abandon").join(" ")), pem: v(j("-----BEGIN ", "PRIVATE", " KEY-----\nMIIE")),
};
const n = fleet.isSecretEnvName;
out.names = Object.fromEntries(["APEX_OPERATOR_KEY", "APEX_SOL_KEYPAIR_FILE", "SOL_JITO_AUTH_UUID", "KEEPER_RELAY_AUTH_KEY_FILE", "GITHUB_TOKEN",
  "APEX_TELEGRAM_OWNER_CHAT_ID", "FLASHBOTS_SIGNER", "APEX_TOKEN_USDE_ADDRESS", "FIREPIT_TOKEN_JAR", "SUI_MEV_SIGNER_LOCK_DIR", "PGA_RPC_URLS_1",
  "SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY", "APEX_V3_EXTRA_TOKENS"].map((k) => [k, n(k)]));
console.log(JSON.stringify(out));
"""


@needs_node
def test_build_child_env_hands_each_bot_only_its_own_secrets(tmp_path: Path) -> None:
    out = _harness(tmp_path, "isolation.mjs", ISOLATION_HARNESS)
    bots = out["bots"]
    assert set(bots) == set(EXPECTED_SECRETS) and len(bots) == 14
    for bot_id, want in EXPECTED_SECRETS.items():
        got = set(bots[bot_id]["secrets"])
        assert got == want, (bot_id, sorted(got ^ want))
        assert bots[bot_id]["values_intact"] and bots[bot_id]["public_intact"], bot_id   # admitted values and every public var pass unchanged
        assert bots[bot_id]["armed_values"] == ["0"], bot_id                              # nothing armed in any of these children
        assert not got & NEVER, bot_id                                                    # Telegram, the alert webhook, a CI token: no bot
    solana_or_sui = {k for k in set().union(*EXPECTED_SECRETS.values()) if k.startswith(("APEX_SOL_", "APEX_SUI_", "SOL_", "MEME_", "JITO_",
                                                                                          "HELIUS_", "TRITON_"))}
    for bot_id in (*EVM_BOTS, *MEV_FAMILY):                                               # EVM / HyperEVM bots: no Solana, Sui or Telegram secret
        assert not set(bots[bot_id]["secrets"]) & solana_or_sui, bot_id
    for bot_id in ("sol_jito_bot", "meme_jito_bot"):                                      # Solana bots: no EVM, HyperEVM, Sui or Telegram secret
        assert all(k.startswith(("APEX_SOL_", "SOL_", "MEME_", "JITO_", "HELIUS_", "TRITON_")) for k in bots[bot_id]["secrets"]), bot_id
    assert "MEME_JITO_SWAP_API_KEY" not in bots["sol_jito_bot"]["secrets"] and "SOL_JITO_AUTH_UUID" not in bots["meme_jito_bot"]["secrets"]
    for bot_id in MEV_FAMILY:                                                             # HyperEVM: never Flashbots or the five EVM bots' keys
        assert not {k for k in bots[bot_id]["secrets"] if k.startswith(("FLASHBOTS_", "APEX_EVM_", "KEEPER_"))}, bot_id
    assert "APEX_OPERATOR_KEY" not in bots["mev_bot_felix_v3"]["secrets"] and "APEX_FELIX_KEEPER_KEY" not in bots["mev_bot"]["secrets"]
    assert "APEX_OPERATOR_KEY" not in bots["mev_bot_atom"]["secrets"]
    for bot_id in ("pga_gas_optimizer", "hypercore_evm_arb"):                             # read-only scanners: zero secret-named variables
        assert bots[bot_id]["allowed_secret_patterns"] == 0, bot_id
        assert all(re.search(r"_URLS?(_\d+)?$", k) for k in bots[bot_id]["secrets"]), bot_id
    # a table without a policy (tests, the soak harness's already-stripped env) keeps the old passthrough, minus Telegram; a plain object
    # carrying a production id still gets that bot's policy
    every = set().union(*EXPECTED_SECRETS.values()) | NEVER
    legacy_want = every - {"APEX_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID"}
    assert set(out["legacy"]["null_spec"]) == legacy_want and set(out["legacy"]["unknown_id"]) == legacy_want
    assert set(out["legacy"]["production_id_plain_object"]) == EXPECTED_SECRETS["pga_gas_optimizer"]
    # the plan reports names only, never a value, and its isolation report agrees with the matrix
    for profile, report in out["plan"].items():
        assert report["leaked_values"] == [], profile
        for bot_id, iso in report["isolation"].items():
            if iso["sensitive_names_passed"] or iso["sensitive_names_withheld"]:
                assert iso["mode"] == "PER_BOT_ALLOWLIST" and set(iso["sensitive_names_passed"]) == EXPECTED_SECRETS[bot_id], (profile, bot_id)
    assert out["plan"]["tokyo-v3"]["isolation"]["mev_bot"]["sensitive_names_passed"] == []                    # DISABLED there: no env at all
    c = out["classify"]
    assert c["path_key"] and c["query_key"] and c["userinfo"] and c["list_second_private"] and c["hex"] and c["keypair"] and c["mnemonic"]
    assert c["pem"] and not c["public_rpc"] and not c["public_jito"] and not c["address"] and not c["number"] and not c["empty"]
    names = out["names"]
    assert all(names[k] for k in ("APEX_OPERATOR_KEY", "APEX_SOL_KEYPAIR_FILE", "SOL_JITO_AUTH_UUID", "KEEPER_RELAY_AUTH_KEY_FILE",
                                  "GITHUB_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID", "FLASHBOTS_SIGNER"))
    assert not any(names[k] for k in ("APEX_TOKEN_USDE_ADDRESS", "FIREPIT_TOKEN_JAR", "SUI_MEV_SIGNER_LOCK_DIR", "PGA_RPC_URLS_1",
                                      "SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY", "APEX_V3_EXTRA_TOKENS"))


READS_HARNESS = r"""
// Every secret-named or endpoint variable a bot's OWN code reads (its entry for the mev_bot kit, whose other modules serve other entry
// points; its own folder's import closure and env.example otherwise; the shared EVM / Solana signers' key names for the bots that load
// them) must reach that bot with a secret-shaped value.
const signer = await import(pathToFileURL(path.join(ROOT, "keepers_evm", "evm_live_signer.mjs")).href);
const READ_RE = /\benv\s*\??\.\s*([A-Z][A-Z0-9_]+)\b|\benv\s*\??\.?\s*\[\s*["'`]([A-Z][A-Z0-9_]+)["'`]\s*\]/g;
const CONST_RE = /\b[A-Z_]*ENV[A-Z_]*\s*=\s*["']([A-Z][A-Z0-9_]+)["']/g;
const URLISH = /(?:^|_)(?:URLS?|URIS?|RPCS?|WSS?|ENDPOINTS?)(?:_|$)/;
function closure(entry) {
  const seen = new Set();
  const stack = [entry];
  while (stack.length) {
    const file = stack.pop();
    if (seen.has(file) || !fs.existsSync(file)) continue;
    seen.add(file);
    const text = fs.readFileSync(file, "utf8");
    for (const m of text.matchAll(/(?:import|export)\s[^;]*?from\s*["'](\.{1,2}\/[^"']+)["']|import\(\s*["'](\.{1,2}\/[^"']+)["']\s*\)/g)) {
      stack.push(path.resolve(path.dirname(file), m[1] || m[2]));
    }
  }
  return [...seen];
}
const reads = (files) => new Set(files.flatMap((f) => [...fs.readFileSync(f, "utf8").matchAll(READ_RE)].map((m) => m[1] || m[2])));
const consts = (files) => new Set(files.flatMap((f) => [...fs.readFileSync(f, "utf8").matchAll(CONST_RE)].map((m) => m[1])));
const SECRET_VALUE = j("0x", "d4".repeat(32));
const CRED_URL = j("https://", "user", ":", "pw".repeat(8), "@node.example.invalid/v2/", "K".repeat(24));
const out = {};
for (const spec of [...fleet.FLEET, ...fleet.V3_EXTENDED_FLEET]) {
  const entry = path.join(ROOT, spec.entry);
  const botDir = path.join(ROOT, spec.entry.split("/")[0]);
  const files = closure(entry);
  const own = files.filter((f) => f.startsWith(botDir + path.sep));
  const kit = spec.entry.startsWith("mev_bot/");
  const found = new Map();
  for (const n of reads(kit ? [entry] : own)) if (fleet.isSecretEnvName(n)) found.set(n, "secret");
  for (const n of consts(files)) if (fleet.isSecretEnvName(n)) found.set(n, "secret");
  for (const n of reads(own)) if (!found.has(n) && URLISH.test(n)) found.set(n, "url");
  const example = path.join(botDir, "env.example");
  if (!kit && fs.existsSync(example)) {
    for (const m of fs.readFileSync(example, "utf8").matchAll(/^\s*#?\s*([A-Z][A-Z0-9_]+)\s*=/gm)) {
      if (fleet.isSecretEnvName(m[1])) found.set(m[1], "secret");
      else if (URLISH.test(m[1]) && !found.has(m[1])) found.set(m[1], "url");
    }
  }
  let prefix = null;
  for (const f of fs.readdirSync(botDir).filter((x) => x.endsWith(".mjs"))) {
    const m = fs.readFileSync(path.join(botDir, f), "utf8").match(new RegExp(`prefix:\\s*"([A-Z0-9_]+)",\\s*armedKey:\\s*"${spec.liveArmedKey}"`));
    if (m) prefix = m[1];
  }
  if (prefix) for (const n of [...signer.keySourceCandidates(prefix), ...signer.relayAuthKeyCandidates(prefix)]) found.set(n, "secret");
  const refused = [];
  for (const [n, kind] of found) {
    if (/ARMED$/.test(n)) continue;
    const value = kind === "secret" ? SECRET_VALUE : CRED_URL;
    if (fleet.buildChildEnv({ [n]: value }, spec)[n] !== value) refused.push(n);
  }
  out[spec.id] = { prefix, names: [...found.keys()].sort(), refused: refused.sort() };
}
console.log(JSON.stringify(out));
"""


@needs_node
def test_every_secret_and_endpoint_variable_a_bot_reads_still_reaches_that_bot(tmp_path: Path) -> None:
    out = _harness(tmp_path, "reads.mjs", READS_HARNESS)
    assert set(out) == set(EXPECTED_SECRETS)
    for bot_id, row in out.items():
        assert row["refused"] == [], (bot_id, row["refused"])
    # the scan really saw each bot's signer names (so an empty `refused` is not an empty scan)
    must = {
        "mev_bot": {"APEX_OPERATOR_KEY", "APEX_SEARCHER_KEY", "APEX_DEPLOYER_KEY"},
        "mev_bot_v3": {"APEX_OPERATOR_KEY", "APEX_DEPLOYER_KEY"},
        "mev_bot_felix_v3": {"APEX_FELIX_KEEPER_KEY", "APEX_HYPEREVM_WS_URL"},
        "mev_bot_atom": {"APEX_ATOM_SOLVER_KEY", "APEX_ATOM_API_KEY", "APEX_HYPEREVM_RPC_URL"},
        "sui_mev_bot": {"APEX_SUI_PRIVATE_KEY", "APEX_SUI_PRIVATE_KEY_FILE"},
        "sol_jito_bot": {"APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE", "SOL_JITO_AUTH_UUID", "SOL_JITO_JUPITER_API_KEY", "SOL_RPC_PRIMARY_URL"},
        "meme_jito_bot": {"APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE", "MEME_JITO_AUTH_UUID", "MEME_JITO_SWAP_API_KEY", "MEME_JITO_RPC_URLS"},
        "pga_gas_optimizer": {"PGA_RPC_URLS_999"},
        "hypercore_evm_arb": {"HYPERCORE_ARB_RPC_URLS", "HYPERCORE_ARB_WS_URLS"},
    }
    for bot_id, names in must.items():
        assert names <= set(out[bot_id]["names"]), (bot_id, sorted(names - set(out[bot_id]["names"])))
    prefixes = {"keepers_evm": "KEEPER", "evm_hidden_edges_bot": "HIDDEN_EDGES", "univ4_fluid_bot": "UNIV4_FLUID",
                "oracle_rebase_bot": "ORACLE_REBASE", "stablecoin_depeg_bot": "STABLE_DEPEG"}
    for bot_id, prefix in prefixes.items():
        assert out[bot_id]["prefix"] == prefix, bot_id
        for name in (f"{prefix}_PRIVATE_KEY_FILE", f"{prefix}_PRIVATE_KEY", f"{prefix}_RELAY_AUTH_KEY_FILE", "APEX_EVM_OPERATOR_PRIVATE_KEY_FILE"):
            assert name in out[bot_id]["names"], (bot_id, name)


# ================================================================================== 2. meme_jito_bot gas-floor watchdog
MEME_HARNESS = r"""
const STUB = `
import fs from "node:fs";
import path from "node:path";
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const armed = Object.fromEntries(Object.entries(process.env).filter(([k]) => /ARMED$/i.test(k)));
fs.writeFileSync(path.join(dir, "env_seen.json"), JSON.stringify({ names: Object.keys(process.env).sort(), armed }));
setInterval(() => { if (fs.existsSync(path.join(dir, "HALT"))) process.exit(3); }, 25);
`;
function setup(tag, { armed = false, payload = null, tunables = {} } = {}) {
  const dir = tmpRoot(tag);
  const entry = path.join(dir, "meme_jito_bot", "meme_jito_runner.mjs");
  fs.mkdirSync(path.dirname(entry), { recursive: true });
  fs.writeFileSync(entry, STUB);
  const stateDir = path.join(dir, "state", "paper", "meme_jito_bot");
  fs.mkdirSync(stateDir, { recursive: true });
  if (payload) fs.writeFileSync(path.join(stateDir, "keeper_status.json"), JSON.stringify(payload));
  const cfg = fleet.resolveConfig({ root: dir, only: ["meme_jito_bot"], tunables: { ...FAST, ...tunables },
    bots: armed ? { meme_jito_bot: { allowLive: true } } : undefined });
  const env = cleanEnv({ ...SECRETS, ...(armed ? { APEX_FLEET_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" } : {}) });
  return { dir, stateDir, cfg, sup: new fleet.FleetSupervisor({ cfg, env, lock: false }) };
}
const out = { spec: {}, resolved: {} };
const spec = fleet.FLEET.find((b) => b.id === "meme_jito_bot");
out.spec = { statusFile: spec.statusFile, gasStatusFile: spec.gasStatusFile, gasAsset: spec.gasAsset, floor: fleet.GAS_FLOOR_SPECS.SOL.minBalance,
  floorBaseUnits: fleet.GAS_FLOOR_SPECS.SOL.minBaseUnits.toString() };
const real = fleet.resolveConfig({ root: ROOT, only: ["meme_jito_bot"] }).bots.find((b) => b.id === "meme_jito_bot");
out.resolved = { statusPath: real.statusPath, gasStatusPath: path.relative(ROOT, real.gasStatusPath).split(path.sep).join("/") };
const plan = fleet.buildPlan(fleet.resolveConfig({ root: ROOT, profile: "all" }), cleanEnv()).bots.find((b) => b.id === "meme_jito_bot");
out.plan = { status_file: plan.status_file, deadman_stale_ms: plan.deadman_stale_ms, gas_status_file: plan.gas_status_file, gas_floor: plan.gas_floor };

// a. armed with fresh telemetry below 0.5 SOL: halted before it ever spawns, with the distinct gas-floor marker
{
  const t = setup("meme-breach", { armed: true, payload: { liveArmed: true, gasAsset: "SOL", gas_balance_base_units: "100000000", gasObservedAtMs: Date.now() } });
  t.sup.start();
  const b = t.sup.bots.get("meme_jito_bot");
  const snap = t.sup.snapshot();
  out.armed_breach = { state: b.state, starts: b.totalStarts, live: b.liveEffective, gas: snap.bots.meme_jito_bot.gas_watchdog,
    halt: fs.readFileSync(path.join(t.stateDir, "HALT"), "utf8").split(" ")[0], health: fleet.buildHealthSnapshot(snap) };
  await t.sup.shutdown("test");
  rmTree(t.dir);
}
// b. armed above the floor: runs; the same file then reports 0.1 SOL and the running bot is stopped and halted
{
  const status = { liveArmed: true, gasAsset: "SOL", gas_balance_base_units: "600000000", gasObservedAtMs: Date.now() };
  const t = setup("meme-ok", { armed: true, payload: status });
  const srv = await fleet.startMetricsServer({ supervisor: t.sup, port: 0 });
  try {
    t.sup.start();
    await waitFor(() => t.sup.bots.get("meme_jito_bot").alive(), "meme running");
    const seen = await waitFor(() => JSON.parse(fs.readFileSync(path.join(t.stateDir, "env_seen.json"), "utf8")), "meme env dump");
    const ok = { gas: t.sup.bots.get("meme_jito_bot").gasWatchdog, health: await getHealth(srv.port), seen };
    fs.writeFileSync(path.join(t.stateDir, "keeper_status.json"), JSON.stringify({ ...status, gas_balance_base_units: "100000000", gasObservedAtMs: Date.now() }));
    await waitFor(() => t.sup.bots.get("meme_jito_bot").state === "BOT_HALTED" && !t.sup.anyChildAlive(), "meme gas halt");
    out.armed_ok_then_breach = { ok, after: { state: t.sup.bots.get("meme_jito_bot").state, gas: t.sup.bots.get("meme_jito_bot").gasWatchdog,
      halt: fs.readFileSync(path.join(t.stateDir, "HALT"), "utf8").split(" ")[0], health: await getHealth(srv.port),
      events: readEvents(t.cfg).filter((e) => e.bot === "meme_jito_bot").map((e) => e.type) } };
  } finally {
    await srv.close();
    await t.sup.shutdown("test");
    rmTree(t.dir);
  }
}
// c. armed but the reading is 10 minutes old: fail closed
{
  const t = setup("meme-stale", { armed: true, payload: { gas_balance_base_units: "600000000", gasObservedAtMs: Date.now() - 600000 } });
  t.sup.start();
  out.armed_stale = { state: t.sup.bots.get("meme_jito_bot").state, gas: t.sup.bots.get("meme_jito_bot").gasWatchdog.status };
  await t.sup.shutdown("test");
  rmTree(t.dir);
}
// d. disarmed, no gas fields, an hour-old status file and a tiny deadman: healthy, unreported, never killed (no mtime deadman)
{
  const t = setup("meme-paper", { payload: { mode: "SHADOW", liveArmed: false }, tunables: { heartbeatGraceMs: 50, heartbeatStaleMs: 200 } });
  const old = (Date.now() - 3600000) / 1000;
  fs.utimesSync(path.join(t.stateDir, "keeper_status.json"), old, old);
  const srv = await fleet.startMetricsServer({ supervisor: t.sup, port: 0 });
  try {
    t.sup.start();
    await waitFor(() => t.sup.bots.get("meme_jito_bot").alive(), "meme running disarmed");
    await sleep(800);
    const b = t.sup.bots.get("meme_jito_bot");
    const snap = t.sup.snapshot();
    out.disarmed = { state: b.state, alive: b.alive(), starts: b.totalStarts, heartbeat: b.heartbeat, gas: b.gasWatchdog.status,
      telemetry: t.sup.readGasTelemetry(b), health: await getHealth(srv.port), status_file: snap.bots.meme_jito_bot.status_file,
      gas_status_file: snap.bots.meme_jito_bot.gas_status_file, deadman_events: readEvents(t.cfg).filter((e) => e.type === "DEADMAN_STALE").length };
  } finally {
    await srv.close();
    await t.sup.shutdown("test");
    rmTree(t.dir);
  }
}
console.log(JSON.stringify(out));
process.exit(0);
"""


@needs_node
def test_meme_jito_bot_gas_watchdog_reads_keeper_status_without_an_mtime_deadman(tmp_path: Path) -> None:
    out = _harness(tmp_path, "meme.mjs", MEME_HARNESS)
    assert out["spec"] == {"statusFile": None, "gasStatusFile": "keeper_status.json", "gasAsset": "SOL", "floor": "0.5", "floorBaseUnits": "500000000"}
    assert out["resolved"] == {"statusPath": None, "gasStatusPath": "state/paper/meme_jito_bot/keeper_status.json"}
    assert out["plan"] == {"status_file": None, "deadman_stale_ms": None, "gas_status_file": "state/paper/meme_jito_bot/keeper_status.json",
                           "gas_floor": "0.5"}
    a = out["armed_breach"]
    assert (a["state"], a["starts"], a["live"], a["halt"]) == ("BOT_HALTED", 0, "1", "APEX_FLEET_GAS_FLOOR_HALT")
    assert (a["gas"]["status"], a["gas"]["asset"], a["gas"]["observed_base_units"], a["gas"]["floor_base_units"]) == (
        "GAS_FLOOR_BREACHED", "SOL", "100000000", "500000000")
    assert a["health"]["ok"] is False and a["health"]["status"] == "GAS_FLOOR_BREACHED" and a["health"]["gas_floor_breached"] == ["meme_jito_bot"]
    b = out["armed_ok_then_breach"]
    assert b["ok"]["gas"]["status"] == "OK" and b["ok"]["gas"]["observed_base_units"] == "600000000"
    assert b["ok"]["health"]["status"] == 200 and b["ok"]["health"]["body"]["status"] == "HEALTHY"
    seen = b["ok"]["seen"]                                                          # through a real spawn: armed key "1" alone, own secrets only
    assert seen["armed"]["MEME_JITO_LIVE_ARMED"] == "1" and [k for k, v in seen["armed"].items() if v == "1"] == ["MEME_JITO_LIVE_ARMED"]
    assert EXPECTED_SECRETS["meme_jito_bot"] <= set(seen["names"])
    assert not (set(seen["names"]) & ((set().union(*EXPECTED_SECRETS.values()) | NEVER) - EXPECTED_SECRETS["meme_jito_bot"]))
    after = b["after"]
    assert (after["state"], after["gas"]["status"], after["halt"]) == ("BOT_HALTED", "GAS_FLOOR_BREACHED", "APEX_FLEET_GAS_FLOOR_HALT")
    assert after["health"]["status"] == 503 and "GAS_FLOOR_BREACHED" in after["events"] and "BOT_STOP_REQUESTED" in after["events"]
    assert out["armed_stale"] == {"state": "BOT_HALTED", "gas": "STALE_TELEMETRY_FAIL_CLOSED"}
    d = out["disarmed"]
    assert (d["state"], d["alive"], d["starts"], d["heartbeat"], d["deadman_events"]) == ("RUNNING", True, 1, None, 0)
    assert d["gas"] == "UNREPORTED_PAPER" and d["telemetry"] is None
    assert d["health"]["status"] == 200 and d["health"]["body"]["ok"] is True and d["health"]["body"]["status"] == "HEALTHY"
    assert d["status_file"] is None and d["gas_status_file"] == "state/paper/meme_jito_bot/keeper_status.json"


# ================================================================================== 3. profiles, exclusivity, dual-key arming
@needs_node
def test_dry_run_plan_all_and_every_older_profile_stay_the_eleven_disarmed() -> None:
    ids = _fleet_ids()
    for profile, supervised in (("all", 11), ("tokyo", 9), ("tokyo-mev", 8), ("tokyo-sui", 1), ("eu-solana-meme", 2), ("solana", 2)):
        r = _plan("--profile", profile, env={"APEX_FLEET_LIVE_ARMED": "1", "APEX_MEV_LIVE_ARMED": "1", "APEX_MEV_V3_LIVE_ARMED": "1"})
        assert r.returncode == 0, r.stderr
        plan = json.loads(r.stdout)
        assert [b["id"] for b in plan["bots"]] == ids, profile                       # never a v3 row outside the opt-in profiles
        assert (plan["summary"]["bots"], plan["summary"]["supervised"], plan["summary"]["live_armed_effective"]) == (11, supervised, 0), profile
        assert not any(b["opt_in"] for b in plan["bots"]) and all(b["live_armed_keys_required"] == [b["live_armed_key"]] for b in plan["bots"])
    r = _plan()                                                                         # no profile: the eleven, as before
    assert r.returncode == 0 and json.loads(r.stdout)["summary"] == {"bots": 11, "supervised": 11, "not_deployed": 0, "disabled": 0,
                                                                     "live_armed_effective": 0}


@needs_node
def test_tokyo_v3_and_tokyo_atom_resolve_the_v3_bots_disarmed() -> None:
    r = _plan("--profile", "tokyo-v3", env={"APEX_FLEET_LIVE_ARMED": "1", "APEX_MEV_V3_LIVE_ARMED": "1", "APEX_MEV_LIVE_ARMED": "1",
                                            "APEX_FELIX_LIVE_ARMED": "1", "APEX_ATOM_OEV_LIVE_ARMED": "1"})
    assert r.returncode == 0, r.stderr
    plan = json.loads(r.stdout)
    assert plan["profile"] == "tokyo-v3" and plan["summary"]["bots"] == 14 and plan["summary"]["supervised"] == 11
    assert plan["summary"]["live_armed_effective"] == 0                                 # every flag set, no allowLive: nothing armed
    rows = {b["id"]: b for b in plan["bots"]}
    assert {i for i, b in rows.items() if b["plan"] == "SUPERVISE"} == TOKYO_V3
    assert {i for i, b in rows.items() if b["plan"] == "DISABLED"} == {"mev_bot", "sol_jito_bot", "meme_jito_bot"}
    want = {
        "mev_bot_v3": ("mev_bot/v3/v3_fast_keeper.mjs", "state/paper/mev_bot_v3", "keeper_status.json",
                       ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"]),
        "mev_bot_felix_v3": ("mev_bot/v3/v3_felix_ws_keeper.mjs", "state/paper/mev_bot_v3", "felix_v3_keeper_status.json",
                             ["APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"]),
        "mev_bot_atom": ("mev_bot/v3/atom_oev_solver.mjs", "state/paper/mev_bot_atom", "atom_status.json",
                         ["APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"]),
    }
    for bot_id, (entry, state_dir, status, keys) in want.items():
        b = rows[bot_id]
        assert b["entry"] == entry and (ROOT / entry).is_file(), bot_id
        assert b["state_dir"] == state_dir and b["status_file"] == f"{state_dir}/{status}" and b["gas_status_file"] == b["status_file"], bot_id
        assert b["opt_in"] is True and b["live_armed_keys_required"] == keys and b["live_armed_effective"] == "0", bot_id
        assert b["gas_asset"] == "HYPE" and b["gas_floor"] == "0.5" and b["host_profile"] == "tokyo", bot_id
        assert set(keys) <= set(b["armed_keys_forced_to_zero"]), bot_id
    assert rows["mev_bot_v3"]["run_command"] == ["node", "mev_bot/v3/v3_fast_keeper.mjs", "--poll-ms", "1000"]
    assert rows["mev_bot_atom"]["run_command"] == ["node", "mev_bot/v3/atom_oev_solver.mjs"]
    r = _plan("--profile", "tokyo-atom")
    assert r.returncode == 0, r.stderr
    plan = json.loads(r.stdout)
    assert [b["id"] for b in plan["bots"] if b["plan"] == "SUPERVISE"] == ["mev_bot_atom"]
    assert plan["summary"] == {"bots": 14, "supervised": 1, "not_deployed": 0, "disabled": 13, "live_armed_effective": 0}
    r = _plan(env={"APEX_FLEET_PROFILE": "tokyo-v3"})                                   # the compose / systemd route: APEX_FLEET_PROFILE
    assert r.returncode == 0 and json.loads(r.stdout)["profile"] == "tokyo-v3"
    r = _plan("--only", "mev_bot_atom")                                                 # --only naming a v3 bot opts into the v3 table
    assert r.returncode == 0 and [b["id"] for b in json.loads(r.stdout)["bots"] if b["plan"] == "SUPERVISE"] == ["mev_bot_atom"]


@needs_node
def test_mev_bot_and_mev_bot_v3_never_share_a_supervisor(tmp_path: Path) -> None:
    for only in ("mev_bot,mev_bot_v3", "mev_bot_v3,mev_bot,keepers_evm"):
        r = _plan("--only", only)
        assert r.returncode == 2 and "cannot run in the same supervisor instance" in r.stderr, (only, r.stderr)
        assert r.stdout == ""
    out = _harness(tmp_path, "exclusive.mjs", r"""
const out = {};
const tryIt = (fn) => { try { fn(); return "OK"; } catch (e) { return `${e.name}: ${e.message}`; } };
out.resolve_pair = tryIt(() => fleet.resolveConfig({ root: ROOT, only: ["mev_bot", "mev_bot_v3"] }));
out.atom_beside_v25 = tryIt(() => fleet.resolveConfig({ root: ROOT, only: ["mev_bot", "mev_bot_atom"] }));
out.v3_override_unselected = tryIt(() => fleet.resolveConfig({ root: ROOT, bots: { mev_bot_v3: { allowLive: true } } }));
const v25 = fleet.resolveConfig({ root: ROOT, only: ["mev_bot"] }).bots.find((b) => b.id === "mev_bot");
const v3 = fleet.resolveConfig({ root: ROOT, only: ["mev_bot_v3"] }).bots.find((b) => b.id === "mev_bot_v3");
const handBuilt = { ...fleet.resolveConfig({ root: ROOT, only: ["mev_bot"] }), bots: [v25, v3] };
out.supervisor_pair = tryIt(() => new fleet.FleetSupervisor({ cfg: handBuilt, env: cleanEnv(), lock: false }));
out.exclusive_with = v3.exclusiveWith;
console.log(JSON.stringify(out));
""")
    assert out["resolve_pair"].startswith("ConfigError: mev_bot_v3 and mev_bot cannot run in the same supervisor instance")
    assert out["supervisor_pair"].startswith("ConfigError: mev_bot_v3 and mev_bot cannot run")
    assert out["atom_beside_v25"] == "OK"                                              # the Atom solver shares no key or flag with v2.5
    assert out["v3_override_unselected"].startswith("ConfigError: config names mev_bot_v3, an opt-in v3 bot")
    assert out["exclusive_with"] == ["mev_bot"]


DUAL_ARM_HARNESS = r"""
const KEYS = ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED", "APEX_FELIX_LIVE_ARMED", "APEX_ATOM_OEV_LIVE_ARMED", "MEME_JITO_LIVE_ARMED"];
const opted = fleet.resolveConfig({ root: ROOT, profile: "tokyo-v3",
  bots: { mev_bot_v3: { allowLive: true }, mev_bot_felix_v3: { allowLive: true }, mev_bot_atom: { allowLive: true } } });
const plain = fleet.resolveConfig({ root: ROOT, profile: "tokyo-v3" });
const pick = (cfg, id) => cfg.bots.find((b) => b.id === id);
const view = (env) => Object.fromEntries(KEYS.map((k) => [k, env[k]]));
const ALL = { APEX_MEV_V3_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1", APEX_FELIX_LIVE_ARMED: "1", APEX_ATOM_OEV_LIVE_ARMED: "1", MEME_JITO_LIVE_ARMED: "1" };
const out = {};
for (const id of ["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"]) {
  const spec = pick(opted, id);
  const [first, second] = spec.requiredArmedKeys;
  const run = (parent, { fleetLiveArmed = true, s = spec } = {}) => view(fleet.buildChildEnv(parent, s, { fleetLiveArmed }));
  out[id] = {
    required: spec.requiredArmedKeys,
    both: run(ALL),
    first_only: run({ [first]: "1" }),
    second_only: run({ [second]: "1" }),
    fleet_flag_off: run(ALL, { fleetLiveArmed: false }),
    no_allow_live: run(ALL, { s: pick(plain, id) }),
    not_exactly_one: run({ ...ALL, [second]: "true" }),
    conflicting_spelling: run({ ...ALL, [first.toLowerCase()]: "0" }),
  };
}
const sup = new fleet.FleetSupervisor({ cfg: opted, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", ...ALL }), lock: false });
out.effective = Object.fromEntries([...sup.bots].filter(([, b]) => b.spec.enabled).map(([id, b]) => [id, b.liveEffective]));
const half = new fleet.FleetSupervisor({ cfg: opted, env: cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1" }), lock: false });
out.half_effective = Object.fromEntries([...half.bots].filter(([, b]) => b.spec.enabled && b.spec.optIn).map(([id, b]) => [id, b.liveEffective]));
const plan = fleet.buildPlan(opted, cleanEnv({ APEX_FLEET_LIVE_ARMED: "1", ...ALL }));
out.plan = { armed: plan.bots.filter((b) => b.live_armed_effective === "1").map((b) => b.id).sort(), count: plan.summary.live_armed_effective };
console.log(JSON.stringify(out));
"""


@needs_node
def test_a_v3_bot_is_armed_only_with_both_of_its_keys_and_alone(tmp_path: Path) -> None:
    out = _harness(tmp_path, "dual_arm.mjs", DUAL_ARM_HARNESS)
    zero = {"APEX_MEV_V3_LIVE_ARMED": "0", "APEX_MEV_LIVE_ARMED": "0", "APEX_FELIX_LIVE_ARMED": "0", "APEX_ATOM_OEV_LIVE_ARMED": "0",
            "MEME_JITO_LIVE_ARMED": "0"}
    pairs = {"mev_bot_v3": ["APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"], "mev_bot_felix_v3": ["APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"],
             "mev_bot_atom": ["APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"]}
    for bot_id, keys in pairs.items():
        row = out[bot_id]
        assert row["required"] == keys, bot_id
        assert row["both"] == {**zero, **dict.fromkeys(keys, "1")}, bot_id             # all of its own keys "1", every sibling key "0"
        for case in ("first_only", "second_only", "fleet_flag_off", "no_allow_live", "not_exactly_one", "conflicting_spelling"):
            assert row[case] == zero, (bot_id, case)                                    # anything less: every key "0"
    assert out["effective"] == {**dict.fromkeys(TOKYO_V3, "0"), "mev_bot_v3": "1", "mev_bot_felix_v3": "1", "mev_bot_atom": "1"}
    assert out["half_effective"] == {"mev_bot_v3": "0", "mev_bot_felix_v3": "0", "mev_bot_atom": "0"}
    assert out["plan"] == {"armed": ["mev_bot_atom", "mev_bot_felix_v3", "mev_bot_v3"], "count": 3}


# ================================================================================== 4. the disarmed Atom solver is idle, not a crash loop
ATOM_HARNESS = r"""
const [hcFile] = process.argv.slice(3);
const hcCode = fs.readFileSync(hcFile, "utf8");
const STUB = `
import fs from "node:fs";
import path from "node:path";
const dir = process.env.APEX_FLEET_STATE_DIR;
fs.mkdirSync(dir, { recursive: true });
const armed = process.env.APEX_ATOM_OEV_LIVE_ARMED === "1" && process.env.APEX_MEV_V3_LIVE_ARMED === "1";
const gas = armed ? { gas_balance_base_units: "600000000000000000", gasObservedAtMs: Date.now() } : { gas_balance_base_units: null, gasObservedAtMs: null };
fs.writeFileSync(path.join(dir, "atom_status.json"), JSON.stringify({ mode: armed ? "LIVE_ARMED_ATOM_OEV" : "DISARMED", gasAsset: "HYPE", ...gas, updatedAtMs: Date.now() }));
const seen = { names: Object.keys(process.env).sort(), armed: Object.fromEntries(Object.entries(process.env).filter(([k]) => /ARMED$/i.test(k))) };
fs.writeFileSync(path.join(dir, "env_seen.json"), JSON.stringify(seen));
process.exit(0);
`;
function setup(tag, { allowLive = false, env = {}, preGas = false } = {}) {
  const dir = tmpRoot(tag);
  const entry = path.join(dir, "mev_bot", "v3", "atom_oev_solver.mjs");
  fs.mkdirSync(path.dirname(entry), { recursive: true });
  fs.writeFileSync(entry, STUB);
  const stateDir = path.join(dir, "state", "paper", "mev_bot_atom");
  fs.mkdirSync(stateDir, { recursive: true });
  if (preGas) fs.writeFileSync(path.join(stateDir, "atom_status.json"), JSON.stringify({ gas_balance_base_units: "600000000000000000", gasObservedAtMs: Date.now() }));
  const cfg = fleet.resolveConfig({ root: dir, profile: "tokyo-atom", tunables: FAST, bots: allowLive ? { mev_bot_atom: { allowLive: true } } : undefined });
  return { dir, stateDir, cfg, sup: new fleet.FleetSupervisor({ cfg, env: cleanEnv({ ...SECRETS, ...env }), lock: false }) };
}
const out = {};
{
  const t = setup("atom-idle");
  const srv = await fleet.startMetricsServer({ supervisor: t.sup, port: 0 });
  try {
    t.sup.start();
    await waitFor(() => t.sup.bots.get("mev_bot_atom").state === "IDLE_DISARMED", "atom idle");
    await sleep(400);
    const b = t.sup.bots.get("mev_bot_atom");
    const snap = t.sup.snapshot();
    const events = readEvents(t.cfg).filter((e) => e.bot === "mev_bot_atom").map((e) => e.type);
    out.idle = { state: b.state, starts: b.totalStarts, failures: b.totalFailures, summary: snap.summary, events,
      health: await getHealth(srv.port), healthcheck: await runHealthcheck(hcCode, t.dir, srv.port),
      seen: JSON.parse(fs.readFileSync(path.join(t.stateDir, "env_seen.json"), "utf8")) };
  } finally {
    await srv.close();
    await t.sup.shutdown("test");
    rmTree(t.dir);
  }
}
{
  // one of the two flags only: the child sees both "0", so it is disarmed and idles
  const t = setup("atom-half", { allowLive: true, env: { APEX_FLEET_LIVE_ARMED: "1", APEX_ATOM_OEV_LIVE_ARMED: "1" } });
  t.sup.start();
  await waitFor(() => t.sup.bots.get("mev_bot_atom").state === "IDLE_DISARMED", "half-armed atom idle");
  out.half = { live: t.sup.bots.get("mev_bot_atom").liveEffective, armed: JSON.parse(fs.readFileSync(path.join(t.stateDir, "env_seen.json"), "utf8")).armed };
  await t.sup.shutdown("test");
  rmTree(t.dir);
}
{
  // armed (fleet flag, allowLive, both keys): an exit 0 is a crash like any other
  const t = setup("atom-armed", { allowLive: true, preGas: true,
    env: { APEX_FLEET_LIVE_ARMED: "1", APEX_ATOM_OEV_LIVE_ARMED: "1", APEX_MEV_V3_LIVE_ARMED: "1", APEX_MEV_LIVE_ARMED: "1" } });
  t.sup.start();
  await waitFor(() => readEvents(t.cfg).some((e) => e.type === "BOT_BACKOFF" && e.bot === "mev_bot_atom"), "armed atom backoff");
  const events = readEvents(t.cfg).filter((e) => e.bot === "mev_bot_atom").map((e) => e.type);
  out.armed = { live: t.sup.bots.get("mev_bot_atom").liveEffective, idle_events: events.filter((e) => e === "BOT_IDLE_DISARMED").length,
    backoff: events.includes("BOT_BACKOFF"), seen: JSON.parse(fs.readFileSync(path.join(t.stateDir, "env_seen.json"), "utf8")) };
  await t.sup.shutdown("test");
  rmTree(t.dir);
}
console.log(JSON.stringify(out));
process.exit(0);
"""


def _compose_healthcheck(tmp_path: Path) -> Path:
    code = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["fleet-supervisor"]["healthcheck"]["test"][-1]
    f = tmp_path / "healthcheck.js"
    f.write_text(code, encoding="utf-8")
    return f


@needs_node
def test_the_disarmed_atom_solver_is_idle_healthy_and_armed_exit_is_a_crash(tmp_path: Path) -> None:
    out = _harness(tmp_path, "atom.mjs", ATOM_HARNESS, str(_compose_healthcheck(tmp_path)))
    idle = out["idle"]
    assert (idle["state"], idle["starts"], idle["failures"]) == ("IDLE_DISARMED", 1, 0)
    assert idle["summary"] == {"DISABLED": 13, "IDLE_DISARMED": 1}
    assert "BOT_IDLE_DISARMED" in idle["events"] and not {"BOT_BACKOFF", "BOT_QUARANTINED"} & set(idle["events"])
    assert idle["health"]["status"] == 200 and idle["health"]["body"]["ok"] is True and idle["health"]["body"]["status"] == "HEALTHY"
    assert idle["healthcheck"]["code"] == 0, idle["healthcheck"]                        # a tokyo-atom host with nothing running is healthy
    assert all(v == "0" for v in idle["seen"]["armed"].values())
    assert EXPECTED_SECRETS["mev_bot_atom"] <= set(idle["seen"]["names"])              # through a real spawn: the Atom keys, nothing else
    assert not set(idle["seen"]["names"]) & ((set().union(*EXPECTED_SECRETS.values()) | NEVER) - EXPECTED_SECRETS["mev_bot_atom"])
    assert out["half"]["live"] == "0" and out["half"]["armed"]["APEX_ATOM_OEV_LIVE_ARMED"] == "0" and out["half"]["armed"]["APEX_MEV_V3_LIVE_ARMED"] == "0"
    armed = out["armed"]
    assert armed["live"] == "1" and armed["backoff"] is True and armed["idle_events"] == 0
    assert armed["seen"]["armed"]["APEX_ATOM_OEV_LIVE_ARMED"] == "1" and armed["seen"]["armed"]["APEX_MEV_V3_LIVE_ARMED"] == "1"
    assert armed["seen"]["armed"]["APEX_MEV_LIVE_ARMED"] == "0" and armed["seen"]["armed"]["APEX_FELIX_LIVE_ARMED"] == "0"


HEALTHCHECK_HARNESS = r"""
const [hcFile, scenariosFile] = process.argv.slice(3);
const hcCode = fs.readFileSync(hcFile, "utf8");
const scenarios = JSON.parse(fs.readFileSync(scenariosFile, "utf8"));
let current = null;
const srv = await fleet.startMetricsServer({ supervisor: () => current, port: 0 });
const dir = tmpRoot("hc");
fs.mkdirSync(path.join(dir, "state", "paper"), { recursive: true });
const out = {};
try {
  for (const [name, snap] of Object.entries(scenarios)) {
    snap.supervisor.heartbeat_ms = Date.now();
    current = snap;
    fs.writeFileSync(path.join(dir, "state", "paper", "fleet_supervisor_status.json"), JSON.stringify(snap));
    out[name] = await runHealthcheck(hcCode, dir, srv.port);
  }
} finally {
  await srv.close();
  rmTree(dir);
}
console.log(JSON.stringify(out));
"""


def _snapshot(states: dict[str, str], *, sup_state: str = "RUNNING", breached: tuple[str, ...] = (), gas_bad: tuple[str, ...] = ()) -> dict[str, Any]:
    all_ids = [*_fleet_ids(), *V3_IDS]
    bots = {i: "DISABLED" for i in all_ids} | states
    summary: dict[str, int] = {}
    for st in bots.values():
        summary[st] = summary.get(st, 0) + 1

    def gas(i: str) -> dict[str, Any] | None:
        if i in breached:
            return {"status": "GAS_FLOOR_BREACHED", "ok": False, "breached": True}
        if i in gas_bad:
            return {"status": "INVALID_TELEMETRY_FAIL_CLOSED", "ok": False, "breached": False}
        return {"status": "UNREPORTED_PAPER", "ok": True, "breached": False}

    return {
        "schema": "apex.fleet_supervisor.status.v1",
        "supervisor": {"state": sup_state, "profile": "tokyo-v3", "heartbeat_ms": 0, "fleet_live_armed": False},
        "global_halt": {"present": sup_state == "GLOBAL_HALTED"},
        "gas_watchdog": {"breached_bots": sorted(breached), "advisory": True, "missing_telemetry_bots": []},
        "summary": summary,
        "bots": {i: {"state": st, "host_profile": "tokyo", "gas_asset": "HYPE", "live_armed_effective": "0", "total_starts": 1,
                     "total_failures": 0, "gas_watchdog": gas(i)} for i, st in bots.items()},
    }


@needs_node
def test_compose_healthcheck_accepts_idle_disarmed_and_still_fails_everything_else(tmp_path: Path) -> None:
    running = dict.fromkeys(TOKYO_V3 - {"mev_bot_atom"}, "RUNNING")
    scenarios = {
        "tokyo_atom_idle": (_snapshot({"mev_bot_atom": "IDLE_DISARMED"}), 0),
        "tokyo_v3_with_idle_atom": (_snapshot({**running, "mev_bot_atom": "IDLE_DISARMED"}), 0),
        "idle_and_quarantined": (_snapshot({"mev_bot_atom": "IDLE_DISARMED", "pga_gas_optimizer": "QUARANTINED"}), 1),
        "idle_and_gas_breach": (_snapshot({**running, "mev_bot_atom": "IDLE_DISARMED", "mev_bot_v3": "BOT_HALTED"}, breached=("mev_bot_v3",)), 1),
        "idle_with_bad_gas": (_snapshot({"mev_bot_atom": "IDLE_DISARMED"}, gas_bad=("mev_bot_atom",)), 1),
        "idle_and_backoff_nothing_running": (_snapshot({"mev_bot_atom": "IDLE_DISARMED", "mev_bot_v3": "BACKOFF"}), 1),
        "nothing_running": (_snapshot(dict.fromkeys(TOKYO_V3, "BACKOFF")), 1),
        "global_halt": (_snapshot({"mev_bot_atom": "IDLE_DISARMED"}, sup_state="GLOBAL_HALTED"), 1),
        "completed_is_not_idle": (_snapshot({"mev_bot_atom": "COMPLETED"}), 1),
    }
    scen_file = tmp_path / "scenarios.json"
    scen_file.write_text(json.dumps({k: v[0] for k, v in scenarios.items()}), encoding="utf-8")
    out = _harness(tmp_path, "hc.mjs", HEALTHCHECK_HARNESS, str(_compose_healthcheck(tmp_path)), str(scen_file))
    for name, (_snap, want) in scenarios.items():
        assert out[name]["code"] == want, (name, out[name])


# ================================================================================== 5. Dockerfile, compose, lane, sealed kit
def _instructions(text: str) -> list[str]:
    out, buf = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        out.append((buf + line).strip())
        buf = ""
    return out


def _stages() -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    current = ""
    for inst in _instructions(DOCKERFILE.read_text(encoding="utf-8")):
        m = re.fullmatch(r"FROM\s+(?:--platform=\S+\s+)?\S+\s+AS\s+([a-z0-9-]+)", inst, re.I)
        if m:
            current = m.group(1)
            stages[current] = [inst]
        else:
            stages[current].append(inst)
    return stages


def test_dockerfile_runtime_stage_opens_the_code_to_apex_before_switching_user() -> None:
    stages = _stages()
    assert list(stages) == ["rust-builder", "node-runtime", "fleet-build", "fleet", "runtime"]
    runtime = stages["runtime"]
    setup = next(i for i in runtime if i.startswith("RUN useradd"))
    assert "--uid 1000" in setup and "chown -R apex:apex data state logs reports" in setup
    assert "chmod -R a+rX /app /usr/local/bin/node" in setup                          # a umask-077 checkout stays readable as `apex`
    assert setup.index("useradd") < setup.index("chmod -R a+rX /app")
    i_setup, i_user = runtime.index(setup), runtime.index("USER apex")
    assert i_setup < i_user and runtime[-1] == "USER apex" and runtime.count("USER apex") == 1
    assert DOCKERFILE.read_text(encoding="utf-8").strip().splitlines()[-1] == "USER apex"
    # the fleet stage keeps its own fix and gates, and now proves the opt-in tokyo-v3 preset resolves as `apex`, disarmed
    fleet = stages["fleet"]
    assert "chmod -R a+rX /app /usr/local/bin/node" in next(i for i in fleet if i.startswith("RUN useradd"))
    gates = fleet[fleet.index("USER apex") + 1]
    for needle in ("--dry-run-plan --profile all", "p.summary.supervised === 11", "--dry-run-plan --profile tokyo-v3",
                   '["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"].every', '!s.includes("mev_bot")'):
        assert needle in gates, needle


@needs_node
def test_dockerfile_fleet_plan_gates_pass_against_this_checkout() -> None:
    fleet = _stages()["fleet"]
    gates = fleet[fleet.index("USER apex") + 1]
    pipelines = [p for p in gates.removeprefix("RUN ").split(" && node ") if "--dry-run-plan" in p]   # the JS checks hold " && " themselves
    assert len(pipelines) == 2
    for pipe in pipelines:
        plan_cmd, check = pipe.split(" | node -e ", 1)
        script, *args = plan_cmd.removeprefix("node ").split()
        plan = subprocess.run([NODE, str(ROOT / script), *args], capture_output=True, text=True, encoding="utf-8", timeout=60, cwd=str(ROOT),
                              env=_node_env())
        assert plan.returncode == 0, plan.stderr
        code = check.strip()
        assert code.startswith("'") and code.endswith("'"), code
        r = subprocess.run([NODE, "-e", code[1:-1]], input=plan.stdout, capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, (pipe, r.stderr)


def test_compose_documents_the_v3_profiles_with_the_master_switch_pinned() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    c = doc["services"]["fleet-supervisor"]
    env = c["environment"]
    assert env["APEX_FLEET_LIVE_ARMED"] == "0" and env["APEX_FLEET_PROFILE"] == "${APEX_FLEET_PROFILE:-}"
    armed = {k for k in env if "ARMED" in k}
    assert len(armed) == 14 and "APEX_FELIX_LIVE_ARMED" not in armed                  # the Wave 49 / 58 contract: 11 bots + v3 + Atom + master
    assert all(env[k] == "${%s:-0}" % k for k in armed - {"APEX_FLEET_LIVE_ARMED"})
    assert not [k for k in env if re.search(r"KEY|SECRET|TOKEN|PASSWORD|MNEMONIC|SEED", k, re.I)]
    assert env["APEX_ATOM_AUCTION_WS_URL"] == "${APEX_ATOM_AUCTION_WS_URL:-}" and env["APEX_ATOM_BID_URL"] == "${APEX_ATOM_BID_URL:-}"
    lines = text.splitlines()
    i = next(n for n, line in enumerate(lines) if line.strip().startswith("APEX_FLEET_PROFILE:"))
    block = "\n".join(lines[i - 4:i + 1])
    for needle in ("tokyo-v3", "tokyo-atom", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "tokyo-mev", "eu-solana-meme"):
        assert needle in block, needle
    assert "APEX_FELIX_LIVE_ARMED" in text and "CHILD_SECRET_POLICIES" in text and "IDLE_DISARMED" in c["healthcheck"]["test"][-1]
    assert set(doc["x-vps-profiles"]) == {"tokyo-mev", "tokyo-hl-core", "tokyo-sui", "eu-solana-meme", "commercial-terminal"}
    assert c["volumes"] == ["../state/paper:/app/state/paper"] and c["command"] == ["node", "deploy/fleet_supervisor.mjs", "--run"]
    assert ":?" not in json.dumps(c)


def test_supervisor_source_keeps_the_eleven_row_contract_and_its_hygiene() -> None:
    src = SUPERVISOR.read_text(encoding="utf-8")
    rows = re.findall(r'botSpec\(\{ id: "([a-z0-9_]+)",.*?entry: "([^"]+)".*?liveArmedKey: "([A-Z0-9_]+)"', src)
    assert len(rows) == 11 and "mev_bot_v3" not in {r[0] for r in rows}             # the v3 rows use extendedFleetSpec, never botSpec({ id:
    meme = next(line for line in src.splitlines() if 'botSpec({ id: "meme_jito_bot"' in line)
    assert 'statusFile: null' in meme and 'gasStatusFile: "keeper_status.json"' in meme
    for v3 in V3_IDS:
        assert f'extendedFleetSpec({{ id: "{v3}"' in src, v3
    assert '"tokyo-v3": Object.freeze([' in src and '"tokyo-atom": Object.freeze(["mev_bot_atom"])' in src
    assert not re.search(r"\beval\s*\(|new\s+Function\s*\(|\bexec(Sync)?\s*\(|shell:\s*true", src)
    assert not re.search(r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])", src)   # no 64-hex literal anywhere in deploy/


CHANGED = ("deploy/fleet_supervisor.mjs", "deploy/compose.yml", "deploy/Dockerfile", "tests/test_wave59_supervisor_secret_isolation_and_v3_profiles.py")


def test_this_change_set_is_pure_lane_b() -> None:
    res = LG.evaluate_paths(CHANGED, pr_labels=["lane-b"], require_lane_b_label=True)
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_B" and res["lane_a_files"] == []
    assert LG.evaluate_paths(CHANGED, pr_labels=[], require_lane_b_label=True)["verdict"] == "FAIL_MISSING_LANE_B_LABEL"
    mixed = LG.evaluate_paths([*CHANGED, "deploy/test/fleet_supervisor.test.mjs"], pr_labels=["lane-b"], require_lane_b_label=True)
    assert mixed["verdict"] == "FAIL_MIXED_A+B"                                         # deploy/test/ is Lane A: never edited here
    sealed = (ROOT / "mev_bot" / "verify_launch_lock.mjs").read_text(encoding="utf-8").split("export const SEALED_FILES = [", 1)[1].split("];", 1)[0]
    assert not set(CHANGED) & set(re.findall(r'"([^"]+)"', sealed))                    # none of the 18 sealed launch files


@needs_node
def test_the_sealed_launch_kit_still_verifies() -> None:
    r = subprocess.run([NODE, str(ROOT / "mev_bot" / "verify_launch_lock.mjs")], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert r.returncode == 0 and "18/18" in r.stdout, r.stdout + r.stderr
