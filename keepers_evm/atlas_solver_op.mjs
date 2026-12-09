// OEV P7 (lane-b): Atlas v1.6.4 SolverOperation builder + EIP-712 digest + signing with a DEDICATED Atlas solver key.
// DISARMED: building and hashing are pure and always available; signing needs KEEPER_ATLAS_SIGN_ARMED=1 AND
// KEEPER_LIVE_ARMED=1 (both ship 0). Nothing here submits: no network I/O at all (submission and wiring are spec P9).
//
// Source of truth: github.com/FastLane-Labs/atlas @ 083dccd05a2c92e0e9cae90ac404504f741bc493 (Atlas v1.6.4)
//   src/contracts/types/SolverOperation.sol:4-6   SOLVER_TYPEHASH string (12 fields; `signature` is not hashed)
//   src/contracts/types/SolverOperation.sol:11-26 struct field order and types
//   src/contracts/atlas/AtlasVerification.sol:39  EIP712("AtlasVerification", "1.6.4") (OpenZeppelin EIP712 domain)
//   src/contracts/atlas/AtlasVerification.sol:371-373 getSolverPayload = _hashTypedDataV4(_getSolverOpHash(op))
//   src/contracts/atlas/AtlasVerification.sol:378-381 signer = tryRecover(digest, signature), must equal op.from
//   src/contracts/atlas/AtlasVerification.sol:386-403 struct hash: abi.encode(TYPEHASH, fields..., keccak256(data))
//   src/contracts/atlas/AtlasVerification.sol:249-264 solver-fault checks (maxFeePerGas vs user's, solver != Atlas/self)
// Per-chain pins (Atlas, AtlasVerification, DAppControl, solver gas limit 6,000,000) come from P6 ATLAS_PINS.
import fs from "node:fs";
import path from "node:path";
import { ATLAS_PINS } from "./atlas_svr_client.mjs";
import {
  SHARED_OPERATOR_KEY_VARS, SHARED_RELAY_AUTH_KEY_VARS, bigintToBytes, bytesToHex, concatBytes, describeKeySource, functionSelector,
  hexToBytes, keccak256, keccak256Hex, keySourceCandidates, loadSignerFromSource, relayAuthKeyCandidates, signatureToHex,
  toChecksumAddress, utf8Bytes,
} from "./evm_live_signer.mjs";

export const SOLVER_OP_TYPE = "SolverOperation(address from,address to,uint256 value,uint256 gas,uint256 maxFeePerGas,uint256 deadline,"
  + "address solver,address control,bytes32 userOpHash,address bidToken,uint256 bidAmount,bytes data)";
export const SOLVER_OP_FIELDS = Object.freeze([["from", "address"], ["to", "address"], ["value", "uint256"], ["gas", "uint256"],
  ["maxFeePerGas", "uint256"], ["deadline", "uint256"], ["solver", "address"], ["control", "address"], ["userOpHash", "bytes32"],
  ["bidToken", "address"], ["bidAmount", "uint256"], ["data", "bytes"]].map((f) => Object.freeze(f)));
export const SOLVER_TYPEHASH = keccak256Hex(utf8Bytes(SOLVER_OP_TYPE));
const DOMAIN_TYPEHASH = keccak256(utf8Bytes("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"));
export const ATLAS_EIP712_NAME = "AtlasVerification";

// ApexOevSolver (#843) runs only these ApexAtomicFlashExecutorV3 entries; Step = (address,address,address,uint8,uint256,uint256,bytes)
const STEP = "(address,address,address,uint8,uint256,uint256,bytes)[]";
export const V3_PLAN_SELECTORS = Object.freeze([
  `executeFlashSteps(uint8,address,address,uint256,${STEP},address,uint256)`, `executeMorphoPreLiq(address,bytes,${STEP},address,uint256)`,
  `executeBatchSteps(${STEP},address,uint256)`, "executeUniV4Unlock(address,bytes,address,uint256)",
].map(functionSelector));

const ENV_SIGN_ARMED = "KEEPER_ATLAS_SIGN_ARMED";
const ENV_LIVE_ARMED = "KEEPER_LIVE_ARMED";
const ENV_SOLVER_KEY_FILE = "KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE";
export const ATLAS_SIGN_ENV = Object.freeze({ signArmed: ENV_SIGN_ARMED, liveArmed: ENV_LIVE_ARMED, keyFile: ENV_SOLVER_KEY_FILE });

export const SOLVER_OP_REFUSAL = Object.freeze(Object.fromEntries([
  "BAD_AUCTION", "CHAIN_NOT_PINNED", "ATLAS_MISMATCH", "CONTROL_MISMATCH", "BAD_FIELD", "PLAN_SELECTOR_NOT_ALLOWED", "BAD_MIN_NET",
  "BAD_BID", "BID_TOKEN_MISMATCH", "BAD_SOLVER", "GAS_OVER_SOLVER_LIMIT", "MAX_FEE_MISMATCH", "DEADLINE_AFTER_AUCTION",
  "STALE_DEADLINE", "VALUE_NOT_ZERO", "DOMAIN_MISMATCH", "CHAIN_MISMATCH", "DIGEST_MISMATCH", "BAD_FLAG", "NOT_ARMED",
  "NO_ATLAS_KEY", "ATLAS_KEY_REFUSED", "ATLAS_KEY_REUSED", "KEY_SEPARATION_UNPROVEN", "FROM_NOT_SIGNER",
].map((k) => [k, k])));
const R = SOLVER_OP_REFUSAL;
const refuse = (code, detail = "") => Object.freeze({ ok: false, code, detail: String(detail).slice(0, 160) });
const ADDR_RE = /^0x[0-9a-fA-F]{40}$/;
const B32_RE = /^0x[0-9a-fA-F]{64}$/;
const BYTES_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const U256_MAX = (1n << 256n) - 1n;
const ZERO = "0x0000000000000000000000000000000000000000";
const isU256 = (v) => typeof v === "bigint" && v >= 0n && v <= U256_MAX;
const word = (n) => bigintToBytes(n, 32);
const addrWord = (a) => word(BigInt(a));

/** The pinned EIP-712 domain of one chain's AtlasVerification, or null for an unpinned chain. */
export function atlasDomain(chainId) {
  const pin = ATLAS_PINS[String(chainId)];
  return pin ? Object.freeze({ name: ATLAS_EIP712_NAME, version: pin.eip712Version, chainId: pin.chainId,
    verifyingContract: toChecksumAddress(pin.atlasVerification) }) : null;
}

/** The domain must be exactly the pinned one (name, version, chainId, verifyingContract); returns the pin or a refusal. */
function pinnedDomainCheck(domain, chainId) {
  const want = atlasDomain(chainId);
  if (!want) return refuse(R.CHAIN_NOT_PINNED, chainId);
  if (domain == null) return want;
  const same = domain.name === want.name && domain.version === want.version && BigInt(domain.chainId ?? -1) === BigInt(want.chainId)
    && typeof domain.verifyingContract === "string" && domain.verifyingContract.toLowerCase() === want.verifyingContract.toLowerCase();
  return same ? want : refuse(R.DOMAIN_MISMATCH, `${domain.name}/${domain.version}/${domain.chainId}/${domain.verifyingContract}`);
}

/** abi.encode(bytes executorCalldata, uint256 minNetProfit): ApexOevSolver.atlasSolverCall's solverOpData. */
export function encodeSolverOpData(executorCalldata, minNetProfit) {
  const b = hexToBytes(executorCalldata);
  const pad = new Uint8Array((32 - (b.length % 32)) % 32);
  return bytesToHex(concatBytes(word(64n), word(minNetProfit), word(BigInt(b.length)), b, pad));
}

/** keccak256(abi.encode(SOLVER_TYPEHASH, from, to, value, gas, maxFeePerGas, deadline, solver, control, userOpHash, bidToken, bidAmount, keccak256(data))). */
export function solverOpStructHash(op) {
  return keccak256(concatBytes(hexToBytes(SOLVER_TYPEHASH), addrWord(op.from), addrWord(op.to), word(op.value), word(op.gas),
    word(op.maxFeePerGas), word(op.deadline), addrWord(op.solver), addrWord(op.control), hexToBytes(op.userOpHash),
    addrWord(op.bidToken), word(op.bidAmount), keccak256(op.data)));
}

/** EIP-712 digest Atlas checks (getSolverPayload): keccak256(0x1901 || domainSeparator || structHash), domain pinned per chain. */
export function solverOpDigest(op, { chainId, domain = null } = {}) {
  const d = pinnedDomainCheck(domain, chainId);
  if (d.ok === false) return d;
  const sep = keccak256(concatBytes(DOMAIN_TYPEHASH, keccak256(utf8Bytes(d.name)), keccak256(utf8Bytes(d.version)), word(BigInt(d.chainId)),
    addrWord(d.verifyingContract)));
  return Object.freeze({ ok: true, domain: d, digest: bytesToHex(keccak256(concatBytes(Uint8Array.of(0x19, 0x01), sep, solverOpStructHash(op)))) });
}

/**
 * Pure: P6 parsed auction + evaluated plan + P3 bid -> unsigned SolverOperation and its digest, or a named refusal.
 *   auction  parseAuctionResult(...) output (ok, kind "auction", chainId, userOpHash, atlas, control, maxFeePerGas, deadline)
 *   plan     { executorCalldata (one of the four V3 entries), minNetProfit > 0, gas > 0 }
 *   bid      { bidToken (0 = ETH), bidAmount > 0 }; bidFormat (DAppControl getBidFormat), when given, must equal bidToken
 *   from     the Atlas solver signer EOA; solver = our ApexOevSolver; solverGasLimit (on-chain read) can only lower the pin
 * Rules: to = pinned Atlas, value = 0 (ApexOevSolver never borrows), gas <= DAppControl solver gas limit, maxFeePerGas equal
 * to the user op's (Chainlink docs; spec 2.6 rule 7), deadline <= the auction deadline and > headBlock when one is given.
 */
export function buildSolverOperation({ auction, plan, bid, from, solver, bidFormat = null, solverGasLimit = null, maxFeePerGas = null,
  deadline = null, value = 0n, headBlock = null, domain = null } = {}) {
  if (!auction || auction.ok !== true || auction.kind !== "auction") return refuse(R.BAD_AUCTION);
  const pin = ATLAS_PINS[String(auction.chainId)];
  if (!pin) return refuse(R.CHAIN_NOT_PINNED, auction.chainId);
  if (String(auction.atlas).toLowerCase() !== pin.atlas) return refuse(R.ATLAS_MISMATCH, auction.atlas);
  if (String(auction.control).toLowerCase() !== pin.dAppControl) return refuse(R.CONTROL_MISMATCH, auction.control);
  if (typeof auction.userOpHash !== "string" || !B32_RE.test(auction.userOpHash) || !isU256(auction.maxFeePerGas) || !isU256(auction.deadline)) {
    return refuse(R.BAD_AUCTION, "userOpHash / maxFeePerGas / deadline");
  }
  for (const [k, v] of [["from", from], ["solver", solver], ["bidToken", bid?.bidToken]]) {
    if (typeof v !== "string" || !ADDR_RE.test(v)) return refuse(R.BAD_FIELD, k);
  }
  if (from.toLowerCase() === ZERO) return refuse(R.BAD_FIELD, "from");
  if ([ZERO, pin.atlas, pin.atlasVerification].includes(solver.toLowerCase())) return refuse(R.BAD_SOLVER, solver);
  const ex = plan?.executorCalldata;
  if (typeof ex !== "string" || !BYTES_RE.test(ex) || ex.length < 10 || !V3_PLAN_SELECTORS.includes(ex.slice(0, 10).toLowerCase())) {
    return refuse(R.PLAN_SELECTOR_NOT_ALLOWED, typeof ex === "string" ? ex.slice(0, 10) : typeof ex);
  }
  if (!isU256(plan.minNetProfit) || plan.minNetProfit === 0n) return refuse(R.BAD_MIN_NET);
  if (!isU256(bid.bidAmount) || bid.bidAmount === 0n) return refuse(R.BAD_BID);
  if (bidFormat !== null && String(bidFormat).toLowerCase() !== bid.bidToken.toLowerCase()) return refuse(R.BID_TOKEN_MISMATCH, `${bid.bidToken} != ${bidFormat}`);
  if (value !== 0n) return refuse(R.VALUE_NOT_ZERO, value);
  const limit = solverGasLimit !== null && isU256(solverGasLimit) && solverGasLimit < pin.solverGasLimit ? solverGasLimit : pin.solverGasLimit;
  if (!isU256(plan.gas) || plan.gas === 0n || plan.gas > limit) return refuse(R.GAS_OVER_SOLVER_LIMIT, `${plan.gas} > ${limit}`);
  const fee = maxFeePerGas ?? auction.maxFeePerGas;
  if (fee !== auction.maxFeePerGas) return refuse(R.MAX_FEE_MISMATCH, `${fee} != user ${auction.maxFeePerGas}`);
  const dl = deadline ?? auction.deadline;
  if (!isU256(dl) || dl > auction.deadline) return refuse(R.DEADLINE_AFTER_AUCTION, `${dl} > ${auction.deadline}`);
  if (headBlock !== null && dl <= BigInt(headBlock)) return refuse(R.STALE_DEADLINE, `${dl} <= head ${headBlock}`);
  const op = Object.freeze({ from: toChecksumAddress(from), to: toChecksumAddress(pin.atlas), value: 0n, gas: plan.gas, maxFeePerGas: fee,
    deadline: dl, solver: toChecksumAddress(solver), control: toChecksumAddress(pin.dAppControl), userOpHash: auction.userOpHash.toLowerCase(),
    bidToken: toChecksumAddress(bid.bidToken), bidAmount: bid.bidAmount, data: encodeSolverOpData(ex, plan.minNetProfit) });
  const h = solverOpDigest(op, { chainId: pin.chainId, domain });
  if (!h.ok) return h;
  return Object.freeze({ ok: true, chainId: pin.chainId, auctionId: auction.auctionId ?? null, op, domain: h.domain, digest: h.digest });
}

/** "1" -> true, unset / "" / "0" -> false, anything else -> a BAD_FLAG refusal. */
function flagOn(env, name) {
  const v = env?.[name];
  if (v === undefined || v === "" || v === "0") return false;
  return v === "1" ? true : refuse(R.BAD_FLAG, name);
}

/** Both arming flags at exactly "1", or the refusal that blocks signing (no key is read before this passes). */
export function atlasSigningGate(env = process.env) {
  for (const name of [ENV_SIGN_ARMED, ENV_LIVE_ARMED]) {
    const on = flagOn(env, name);
    if (on !== true) return on === false ? refuse(R.NOT_ARMED, name) : on;
  }
  return Object.freeze({ ok: true });
}

/**
 * Load the dedicated Atlas solver key: KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE only (no inline form), read through the signer's
 * readPrivateKeyFile rules. Refused when it is the funds key, the Flashbots reputation key or a shared key (same path, hard
 * link or same address), when any of those is configured but cannot be read to prove the difference, or when its address is
 * in forbiddenAddresses (e.g. the solver contract's owner / treasury). Gated: nothing is read unless both flags are 1.
 */
export function loadAtlasSolverSigner(env = process.env, { fsImpl = fs, platform, uid, forbiddenAddresses = [] } = {}) {
  const gate = atlasSigningGate(env);
  if (!gate.ok) return gate;
  const file = String(env[ENV_SOLVER_KEY_FILE] ?? "").trim();
  if (file === "") return refuse(R.NO_ATLAS_KEY, ENV_SOLVER_KEY_FILE);
  const io = { fsImpl, ...(platform ? { platform } : {}), ...(uid !== undefined ? { uid } : {}) };
  let signer;
  try { signer = loadSignerFromSource(env, { name: ENV_SOLVER_KEY_FILE, kind: "file" }, io); } catch (e) { return refuse(R.ATLAS_KEY_REFUSED, e?.code); }
  const fileId = (f) => { try { const s = fsImpl.statSync(f); return `${s.dev}:${s.ino}`; } catch { return null; } };
  const mine = fileId(file);
  const others = [...keySourceCandidates("KEEPER"), ...relayAuthKeyCandidates("KEEPER"), ...SHARED_OPERATOR_KEY_VARS, ...SHARED_RELAY_AUTH_KEY_VARS];
  for (const name of others) {
    const src = describeKeySource(env, [name]);
    if (!src) continue;
    if (src.kind === "file") {
      const other = String(env[name]).trim();
      if (path.resolve(other) === path.resolve(file) || (mine !== null && fileId(other) === mine)) return refuse(R.ATLAS_KEY_REUSED, name);
    }
    let addr;
    try { addr = loadSignerFromSource(env, src, io).address; } catch { return refuse(R.KEY_SEPARATION_UNPROVEN, name); }
    if (addr.toLowerCase() === signer.address.toLowerCase()) return refuse(R.ATLAS_KEY_REUSED, name);
  }
  if (forbiddenAddresses.some((a) => String(a).toLowerCase() === signer.address.toLowerCase())) return refuse(R.ATLAS_KEY_REUSED, "forbiddenAddresses");
  return Object.freeze({ ok: true, signer });
}

/**
 * Sign a built SolverOperation (65-byte r || s || v, v = 27 + yParity, low-s; the signer self-verifies). Re-checks both flags,
 * re-derives the digest from the op fields under the pinned domain of `chainId`, and requires op.from == signer.address.
 */
export function signSolverOperation(built, { signer, chainId, env = process.env, domain = null } = {}) {
  const gate = atlasSigningGate(env);
  if (!gate.ok) return gate;
  if (!built || built.ok !== true || !built.op) return refuse(R.BAD_AUCTION, "not a built SolverOperation");
  if (Number(chainId) !== built.chainId) return refuse(R.CHAIN_MISMATCH, `${chainId} != ${built.chainId}`);
  const h = solverOpDigest(built.op, { chainId: built.chainId, domain });
  if (!h.ok) return h;
  if (h.digest !== built.digest) return refuse(R.DIGEST_MISMATCH);
  if (!signer || typeof signer.signDigest !== "function" || signer.address.toLowerCase() !== built.op.from.toLowerCase()) return refuse(R.FROM_NOT_SIGNER);
  const signature = signatureToHex(signer.signDigest(hexToBytes(h.digest)));
  return Object.freeze({ ok: true, chainId: built.chainId, digest: h.digest, op: Object.freeze({ ...built.op, signature }) });
}
