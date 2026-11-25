// Shared helpers for the kit's node:test suites.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import { ethers } from "ethers";
import { compileContract, compileSources } from "../compile_contract.mjs";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const KIT_DIR = path.resolve(__dirname, "..");

export function hre() {
  process.chdir(KIT_DIR);                       // hardhat finds hardhat.config.cjs from the working directory
  return require("hardhat");
}

let _executorArtifact = null;
export function executorArtifact() {
  if (!_executorArtifact) _executorArtifact = compileContract().artifact;
  return _executorArtifact;
}

let _mocks = null;
export function mockArtifacts() {
  if (!_mocks) {
    const src = fs.readFileSync(path.join(__dirname, "contracts", "ApexTestMocks.sol"), "utf-8");
    _mocks = compileSources({ "ApexTestMocks.sol": src }).contracts["ApexTestMocks.sol"];
  }
  return _mocks;
}

export async function deploy(signer, art, args = []) {
  const f = new ethers.ContractFactory(art.abi, art.bytecode, signer);
  const c = await f.deploy(...args);
  await c.waitForDeployment();
  return c;
}

export async function deployMock(signer, name, args = []) {
  return deploy(signer, mockArtifacts()[name], args);
}

/** Await a promise that must revert with the named custom error; returns the decoded args. */
export async function expectCustomError(promise, iface, name) {
  try {
    const tx = await promise;
    if (tx && typeof tx.wait === "function") await tx.wait();
  } catch (err) {
    const data = revertData(err);
    if (data) {
      const parsed = iface.parseError(data);
      if (parsed && parsed.name === name) return parsed.args;
      throw new Error(`expected ${name}, got ${parsed ? parsed.name : "undecodable"} (${data.slice(0, 10)})`);
    }
    throw new Error(`expected ${name}, got non-custom revert: ${err.shortMessage || err.message}`);
  }
  throw new Error(`expected revert ${name}, but the call succeeded`);
}

/** Await a promise that must revert (any reason); returns the message. */
export async function expectRevert(promise) {
  try {
    const tx = await promise;
    if (tx && typeof tx.wait === "function") await tx.wait();
  } catch (err) {
    return err.shortMessage || err.message || String(err);
  }
  throw new Error("expected a revert, but the call succeeded");
}

export function revertData(err) {
  let e = err;
  for (let i = 0; i < 6 && e; i++) {
    if (typeof e.data === "string" && e.data.startsWith("0x") && e.data.length >= 10) return e.data;
    if (e.data && typeof e.data.data === "string") return e.data.data;
    if (e.info?.error?.data && typeof e.info.error.data === "string") return e.info.error.data;
    e = e.error || e.info?.error || e.cause;
  }
  return null;
}

export const STEP_V3 = 1;
export const STEP_ALGEBRA = 2;
export const STEP_ROUTER = 3;
export const FLASH_MORPHO = 1;
export const FLASH_AAVE = 2;
export const MAX = ethers.MaxUint256;

export function poolStep(pool, tokenIn, tokenOut, zeroForOne, kind = STEP_V3) {
  return { kind, target: pool, tokenIn, tokenOut, zeroForOne, sqrtPriceLimitX96: 0n, callData: "0x" };
}

export function routerStep(router, tokenIn, tokenOut, callData) {
  return { kind: STEP_ROUTER, target: router, tokenIn, tokenOut, zeroForOne: false, sqrtPriceLimitX96: 0n, callData };
}
