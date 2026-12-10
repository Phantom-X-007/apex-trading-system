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
// solverOp.data is what the merged contracts/ApexOevSolver.sol (#843 round 2) decodes in _authorize: abi.encode(bytes execData,
// uint256 minNetProfit, uint256 maxBid, uint256 validUntil, bytes sig), sig = an EIP-712 SolverAuth(executionEnvironment, bidToken,
// maxBid, execData, minNetProfit, validUntil) signed by solverOp.from under domain ("ApexOevSolver", "1", chainId, the solver),
// 65-byte r||s||v, low-s, v 27/28, one-shot per digest. The same dedicated Atlas key signs both; the auth is signed first because
// its signature is inside solverOp.data, which the Atlas digest covers.
import fs from "node:fs";
import path from "node:path";
import {
  SHARED_OPERATOR_KEY_VARS, SHARED_RELAY_AUTH_KEY_VARS, bigintToBytes, bytesToHex, concatBytes, describeKeySource, functionSelector,
  hexToBytes, isValidAddress, keccak256, keccak256Hex, keySourceCandidates, loadSignerFromSource, recoverAddress, relayAuthKeyCandidates,
  signatureToHex, toChecksumAddress, utf8Bytes,
} from "./evm_live_signer.mjs";
import { ATLAS_PINS, buildResultQuery } from "./atlas_svr_client.mjs";

export const SOLVER_OP_TYPE = "SolverOperation(address from,address to,uint256 value,uint256 gas,uint256 maxFeePerGas,uint256 deadline,"
  + "address solver,address control,bytes32 userOpHash,address bidToken,uint256 bidAmount,bytes data)";
export const SOLVER_OP_FIELDS = Object.freeze([["from", "address"], ["to", "address"], ["value", "uint256"], ["gas", "uint256"],
  ["maxFeePerGas", "uint256"], ["deadline", "uint256"], ["solver", "address"], ["control", "address"], ["userOpHash", "bytes32"],
  ["bidToken", "address"], ["bidAmount", "uint256"], ["data", "bytes"]].map((f) => Object.freeze(f)));
export const SOLVER_TYPEHASH = keccak256Hex(utf8Bytes(SOLVER_OP_TYPE));
const DOMAIN_TYPEHASH = keccak256(utf8Bytes("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"));
export const ATLAS_EIP712_NAME = "AtlasVerification";
// ApexOevSolver.sol SOLVER_AUTH_TYPEHASH (A2) and domainSeparator(): ("ApexOevSolver", "1", block.chainid, address(this))
export const SOLVER_AUTH_TYPE = "SolverAuth(address executionEnvironment,address bidToken,uint256 maxBid,bytes execData,uint256 minNetProfit,"
  + "uint256 validUntil)";
export const SOLVER_AUTH_TYPEHASH = keccak256Hex(utf8Bytes(SOLVER_AUTH_TYPE));
export const SOLVER_AUTH_EIP712 = Object.freeze({ name: "ApexOevSolver", version: "1" });
// validUntil (unix seconds, the contract refuses block.timestamp > validUntil): now + 30 s by default, never beyond now + 120 s.
export const AUTH_TTL_SEC = 30n;
export const AUTH_TTL_MAX_SEC = 120n;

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
  "NO_ATLAS_KEY", "ATLAS_KEY_REFUSED", "ATLAS_KEY_REUSED", "KEY_SEPARATION_UNPROVEN", "FROM_NOT_SIGNER", "BAD_CHECKSUM", "BID_OVER_MAX",
  "AUTH_EXPIRED", "AUTH_TTL_TOO_LONG", "ATLAS_SIGNER_UNVERIFIED",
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
/** null when `v` is a 20-byte hex address that is one-case or valid EIP-55 mixed case, else the refusal for field `k`. */
const addrRefusal = (k, v) => (typeof v !== "string" || !ADDR_RE.test(v) ? refuse(R.BAD_FIELD, k)
  : isValidAddress(v, { allowZero: true }) ? null : refuse(R.BAD_CHECKSUM, k));
const bytesWords = (b) => concatBytes(word(BigInt(b.length)), b, new Uint8Array((32 - (b.length % 32)) % 32));

/** keccak256(abi.encode(EIP712Domain typehash, keccak(name), keccak(version), chainId, verifyingContract)). */
function domainSeparator(d) {
  return keccak256(concatBytes(DOMAIN_TYPEHASH, keccak256(utf8Bytes(d.name)), keccak256(utf8Bytes(d.version)), word(BigInt(d.chainId)),
    addrWord(d.verifyingContract)));
}
const typedDigest = (d, structHash) => bytesToHex(keccak256(concatBytes(Uint8Array.of(0x19, 0x01), domainSeparator(d), structHash)));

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

/**
 * ApexOevSolver._authorize's solverOpData: abi.encode(bytes execData, uint256 minNetProfit, uint256 maxBid, uint256 validUntil,
 * bytes signature). `signature` "0x" is the unsigned form (the contract refuses it: BadSolverAuth).
 */
export function encodeSolverOpData(auth, signature = "0x") {
  const ex = bytesWords(hexToBytes(auth.execData));
  return bytesToHex(concatBytes(word(160n), word(auth.minNetProfit), word(auth.maxBid), word(auth.validUntil), word(160n + BigInt(ex.length)),
    ex, bytesWords(hexToBytes(signature))));
}

/** The solver's EIP-712 domain: ("ApexOevSolver", "1", chainId, verifyingContract = the ApexOevSolver deployment). */
export function solverAuthDomain(chainId, solver) {
  return Object.freeze({ ...SOLVER_AUTH_EIP712, chainId: Number(chainId), verifyingContract: toChecksumAddress(solver) });
}

/** The SolverAuth digest ApexOevSolver recovers (and marks used): 0x1901 || domainSeparator() || keccak256(abi.encode(TYPEHASH, ...)). */
export function solverAuthDigest(auth, { chainId, solver }) {
  return typedDigest(solverAuthDomain(chainId, solver), keccak256(concatBytes(hexToBytes(SOLVER_AUTH_TYPEHASH), addrWord(auth.executionEnvironment),
    addrWord(auth.bidToken), word(auth.maxBid), keccak256(hexToBytes(auth.execData)), word(auth.minNetProfit), word(auth.validUntil))));
}

/**
 * A fresh validUntil per build: now + ttl, but always above every value this issuer handed out before, so an identical plan
 * re-authorised in the same second gets a new SolverAuth digest (the contract executes each digest at most once).
 * The issuer advances only when the value it returns is inside (now, now + maxTtlSec]: a value the builder will refuse
 * (AUTH_TTL_TOO_LONG / AUTH_EXPIRED) is not recorded, so a refused burst cannot push its own cooldown further out.
 */
export function createValidUntilIssuer({ maxTtlSec = AUTH_TTL_MAX_SEC } = {}) {
  let last = 0n;
  return (nowSec, ttlSec) => {
    const v = nowSec + ttlSec > last ? nowSec + ttlSec : last + 1n;
    if (v > nowSec && v <= nowSec + maxTtlSec) last = v;
    return v;
  };
}
const DEFAULT_ISSUER = createValidUntilIssuer();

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
  return Object.freeze({ ok: true, domain: d, digest: typedDigest(d, solverOpStructHash(op)) });
}

/**
 * Every rule on the bytes that get signed that holds without outside inputs (pins and constants only). The builder runs it on
 * what it built; signSolverOperation runs it on what it is handed, because a `built` object is plain data any caller can
 * assemble with consistent digests from the exported hash functions. null when clean, else the refusal.
 */
function signedFieldsRefusal(op, auth, pin) {
  if (!op || typeof op !== "object" || !auth || typeof auth !== "object") return refuse(R.BAD_AUCTION, "op / auth");
  for (const [k, v] of [["from", op.from], ["to", op.to], ["solver", op.solver], ["control", op.control], ["bidToken", op.bidToken],
    ["executionEnvironment", auth.executionEnvironment], ["auth.bidToken", auth.bidToken]]) {
    const bad = addrRefusal(k, v);
    if (bad) return bad;
  }
  if (op.to.toLowerCase() !== pin.atlas) return refuse(R.ATLAS_MISMATCH, op.to);
  if (op.control.toLowerCase() !== pin.dAppControl) return refuse(R.CONTROL_MISMATCH, op.control);
  const from = op.from.toLowerCase();
  const solver = op.solver.toLowerCase();
  if (from === ZERO) return refuse(R.BAD_FIELD, "from");
  if ([ZERO, pin.atlas, pin.atlasVerification].includes(solver)) return refuse(R.BAD_SOLVER, op.solver);
  if ([ZERO, pin.atlas, pin.atlasVerification, solver, from].includes(auth.executionEnvironment.toLowerCase())) {
    return refuse(R.BAD_FIELD, "executionEnvironment");
  }
  if (op.value !== 0n) return refuse(R.VALUE_NOT_ZERO, op.value);
  if (!isU256(op.gas) || op.gas === 0n || op.gas > pin.solverGasLimit) return refuse(R.GAS_OVER_SOLVER_LIMIT, `${op.gas} > ${pin.solverGasLimit}`);
  if (!isU256(op.maxFeePerGas)) return refuse(R.BAD_FIELD, "maxFeePerGas");
  if (!isU256(op.deadline) || op.deadline === 0n) return refuse(R.BAD_FIELD, "deadline");
  if (typeof op.userOpHash !== "string" || !B32_RE.test(op.userOpHash)) return refuse(R.BAD_FIELD, "userOpHash");
  const ex = auth.execData;
  if (typeof ex !== "string" || !BYTES_RE.test(ex) || ex.length < 10 || !V3_PLAN_SELECTORS.includes(ex.slice(0, 10).toLowerCase())) {
    return refuse(R.PLAN_SELECTOR_NOT_ALLOWED, typeof ex === "string" ? ex.slice(0, 10) : typeof ex);
  }
  if (!isU256(auth.minNetProfit) || auth.minNetProfit === 0n) return refuse(R.BAD_MIN_NET);
  if (!isU256(op.bidAmount) || op.bidAmount === 0n) return refuse(R.BAD_BID);
  if (auth.bidToken.toLowerCase() !== op.bidToken.toLowerCase()) return refuse(R.BID_TOKEN_MISMATCH, `${op.bidToken} != auth ${auth.bidToken}`);
  // least privilege: the auth signs exactly the bid, never a wider cap the contract would also accept
  if (!isU256(auth.maxBid) || auth.maxBid !== op.bidAmount) return refuse(R.BID_OVER_MAX, `auth maxBid ${auth.maxBid} != bid ${op.bidAmount}`);
  if (!isU256(auth.validUntil)) return refuse(R.AUTH_EXPIRED, "validUntil");
  if (typeof op.data !== "string" || op.data !== encodeSolverOpData(auth)) return refuse(R.DIGEST_MISMATCH, "data != encode(auth)");
  return null;
}

/**
 * Pure: P6 parsed auction + evaluated plan + P3 bid -> unsigned SolverOperation and its digest, or a named refusal.
 *   auction  parseAuctionResult(...) output (ok, kind "auction", chainId, userOpHash, atlas, control, maxFeePerGas, deadline)
 *   plan     { executorCalldata (one of the four V3 entries), minNetProfit > 0, gas > 0 }
 *   bid      { bidToken (0 = ETH), bidAmount > 0 }; bidFormat (DAppControl getBidFormat), when given, must equal bidToken
 *   from     the Atlas solver signer EOA; solver = our ApexOevSolver; solverGasLimit (on-chain read) can only lower the pin
 *   executionEnvironment  Atlas.getExecutionEnvironment(userOp.from, control) (the SolverAuth binds it); maxBid = the caller's cap
 *   nowSec   current unix time (BigInt seconds); validUntil = validUntilIssuer(nowSec, authTtlSec), fresh per build
 * Rules: to = pinned Atlas, value = 0 (ApexOevSolver never borrows), gas <= DAppControl solver gas limit, maxFeePerGas equal
 * to the user op's (Chainlink docs; spec 2.6 rule 7), deadline <= the auction deadline and > headBlock when one is given,
 * bidAmount <= maxBid, now < validUntil <= now + 120 s; addresses one-case or valid EIP-55.
 * The SolverAuth signs maxBid = bidAmount (least privilege; the contract accepts any bid <= its signed maxBid). The op is returned
 * with the auth signature EMPTY (authSigned false) and `digest` is that op's Atlas digest, an integrity check for
 * signSolverOperation, which inserts the auth signature and so signs a different, final digest.
 */
export function buildSolverOperation({ auction, plan, bid, from, solver, executionEnvironment, maxBid, nowSec, authTtlSec = AUTH_TTL_SEC,
  validUntilIssuer = DEFAULT_ISSUER, bidFormat = null, solverGasLimit = null, maxFeePerGas = null, deadline = null, value = 0n,
  headBlock = null, domain = null } = {}) {
  if (!auction || auction.ok !== true || auction.kind !== "auction") return refuse(R.BAD_AUCTION);
  const pin = ATLAS_PINS[String(auction.chainId)];
  if (!pin) return refuse(R.CHAIN_NOT_PINNED, auction.chainId);
  if (String(auction.atlas).toLowerCase() !== pin.atlas) return refuse(R.ATLAS_MISMATCH, auction.atlas);
  if (String(auction.control).toLowerCase() !== pin.dAppControl) return refuse(R.CONTROL_MISMATCH, auction.control);
  if (typeof auction.userOpHash !== "string" || !B32_RE.test(auction.userOpHash) || !isU256(auction.maxFeePerGas) || !isU256(auction.deadline)) {
    return refuse(R.BAD_AUCTION, "userOpHash / maxFeePerGas / deadline");
  }
  for (const [k, v] of [["from", from], ["solver", solver], ["bidToken", bid?.bidToken], ["executionEnvironment", executionEnvironment],
    ...(bidFormat === null ? [] : [["bidFormat", bidFormat]])]) {
    const bad = addrRefusal(k, v);
    if (bad) return bad;
  }
  if (from.toLowerCase() === ZERO) return refuse(R.BAD_FIELD, "from");
  if ([ZERO, pin.atlas, pin.atlasVerification].includes(solver.toLowerCase())) return refuse(R.BAD_SOLVER, solver);
  const ee = executionEnvironment.toLowerCase();
  if ([ZERO, pin.atlas, pin.atlasVerification, solver.toLowerCase(), from.toLowerCase()].includes(ee)) return refuse(R.BAD_FIELD, "executionEnvironment");
  const ex = plan?.executorCalldata;
  if (typeof ex !== "string" || !BYTES_RE.test(ex) || ex.length < 10 || !V3_PLAN_SELECTORS.includes(ex.slice(0, 10).toLowerCase())) {
    return refuse(R.PLAN_SELECTOR_NOT_ALLOWED, typeof ex === "string" ? ex.slice(0, 10) : typeof ex);
  }
  if (!isU256(plan.minNetProfit) || plan.minNetProfit === 0n) return refuse(R.BAD_MIN_NET);
  if (!isU256(bid.bidAmount) || bid.bidAmount === 0n) return refuse(R.BAD_BID);
  if (!isU256(maxBid) || bid.bidAmount > maxBid) return refuse(R.BID_OVER_MAX, `${bid.bidAmount} > ${maxBid}`);
  if (bidFormat !== null && bidFormat.toLowerCase() !== bid.bidToken.toLowerCase()) return refuse(R.BID_TOKEN_MISMATCH, `${bid.bidToken} != ${bidFormat}`);
  if (value !== 0n) return refuse(R.VALUE_NOT_ZERO, value);
  const limit = solverGasLimit !== null && isU256(solverGasLimit) && solverGasLimit < pin.solverGasLimit ? solverGasLimit : pin.solverGasLimit;
  if (!isU256(plan.gas) || plan.gas === 0n || plan.gas > limit) return refuse(R.GAS_OVER_SOLVER_LIMIT, `${plan.gas} > ${limit}`);
  const fee = maxFeePerGas ?? auction.maxFeePerGas;
  if (fee !== auction.maxFeePerGas) return refuse(R.MAX_FEE_MISMATCH, `${fee} != user ${auction.maxFeePerGas}`);
  const dl = deadline ?? auction.deadline;
  if (!isU256(dl) || dl > auction.deadline) return refuse(R.DEADLINE_AFTER_AUCTION, `${dl} > ${auction.deadline}`);
  if (headBlock !== null && dl <= BigInt(headBlock)) return refuse(R.STALE_DEADLINE, `${dl} <= head ${headBlock}`);
  const dom = pinnedDomainCheck(domain, pin.chainId);    // before the issuer: a refused build never consumes a validUntil
  if (dom.ok === false) return dom;
  if (!isU256(nowSec)) return refuse(R.BAD_FIELD, "nowSec");
  if (!isU256(authTtlSec) || authTtlSec === 0n || authTtlSec > AUTH_TTL_MAX_SEC) return refuse(R.AUTH_TTL_TOO_LONG, authTtlSec);
  const make = (validUntil) => {
    const auth = Object.freeze({ executionEnvironment: toChecksumAddress(executionEnvironment), bidToken: toChecksumAddress(bid.bidToken),
      maxBid: bid.bidAmount, execData: ex.toLowerCase(), minNetProfit: plan.minNetProfit, validUntil });
    const op = Object.freeze({ from: toChecksumAddress(from), to: toChecksumAddress(pin.atlas), value: 0n, gas: plan.gas, maxFeePerGas: fee,
      deadline: dl, solver: toChecksumAddress(solver), control: toChecksumAddress(pin.dAppControl), userOpHash: auction.userOpHash.toLowerCase(),
      bidToken: auth.bidToken, bidAmount: bid.bidAmount, data: encodeSolverOpData(auth) });
    return { auth, op };
  };
  // Every rule that does not depend on the issued value runs on a probe first (same fields, a placeholder validUntil), so the
  // issuer is only consumed by a build that passes them: no refused build (zero deadline, bad field) can use up a validUntil.
  const probe = make(nowSec);                          // any in-range placeholder: these rules only need validUntil to be a uint256
  const probeBad = signedFieldsRefusal(probe.op, probe.auth, pin);
  if (probeBad) return probeBad;
  const validUntil = validUntilIssuer(nowSec, authTtlSec);
  if (!isU256(validUntil) || validUntil <= nowSec) return refuse(R.AUTH_EXPIRED, `${validUntil} <= now ${nowSec}`);
  if (validUntil > nowSec + AUTH_TTL_MAX_SEC) return refuse(R.AUTH_TTL_TOO_LONG, `${validUntil} > now ${nowSec} + ${AUTH_TTL_MAX_SEC}`);
  const { auth, op } = make(validUntil);
  const bad = signedFieldsRefusal(op, auth, pin);
  if (bad) return bad;
  const h = solverOpDigest(op, { chainId: pin.chainId, domain });
  if (!h.ok) return h;
  return Object.freeze({ ok: true, chainId: pin.chainId, auctionId: auction.auctionId ?? null, op, domain: h.domain, digest: h.digest, auth,
    authDomain: solverAuthDomain(pin.chainId, op.solver), authDigest: solverAuthDigest(auth, { chainId: pin.chainId, solver: op.solver }),
    authSigned: false });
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

// Signers the dedicated-key loader produced and verified: handle -> { inner, address, file, io, forbidden }. Module-private, so
// no caller can mint or forge an entry; the handle the loader returns exposes only `address` (no signDigest to borrow or swap).
const ATLAS_SIGNERS = new WeakMap();
/**
 * Read the dedicated Atlas key through the signer's key-file rules and return it WITH the identity of the very descriptor the
 * key bytes came from: "dev:ino" of the fstat that readPrivateKeyFile takes on the open descriptor it then reads. One read,
 * one identity: there is no separate stat that could look at another file than the one that yielded the key, so a file swapped
 * in at any moment is either the file whose identity is reported or is not read at all. `id` is null when the read did not come
 * from exactly one fstat'ed descriptor or the filesystem reports no identity. Throws what loadSignerFromSource throws.
 */
function loadAtlasKey(env, io) {
  const base = io.fsImpl ?? fs;
  const open = new Map();                              // fd -> the fstat taken on it
  const ids = [];                                      // identity of each descriptor a key read came from
  const tracked = Object.create(base, {
    fstatSync: { value: (fd, ...a) => { const s = base.fstatSync(fd, ...a); open.set(fd, s); return s; } },
    readFileSync: { value: (src, ...a) => {
      const s = open.get(src);
      const out = base.readFileSync(src, ...a);
      ids.push(s && s.dev !== undefined && s.ino !== undefined ? `${s.dev}:${s.ino}` : null);
      return out;
    } },
    closeSync: { value: (fd, ...a) => { open.delete(fd); return base.closeSync(fd, ...a); } },
  });
  const inner = loadSignerFromSource(env, { name: ENV_SOLVER_KEY_FILE, kind: "file" }, { ...io, fsImpl: tracked });
  return { inner, id: ids.length === 1 ? ids[0] : null };
}
const SIBLING_KEY_VARS = Object.freeze([...keySourceCandidates("KEEPER"), ...relayAuthKeyCandidates("KEEPER"), ...SHARED_OPERATOR_KEY_VARS,
  ...SHARED_RELAY_AUTH_KEY_VARS]);

/**
 * Key separation for one Atlas signer address against every configured sibling key (funds, Flashbots reputation, shared operator
 * and shared reputation, file or inline): same path or hard link to `file` (when known), or the same address, is ATLAS_KEY_REUSED;
 * a sibling that is configured but cannot be read to prove the difference is KEY_SEPARATION_UNPROVEN. Also refuses an address in
 * `forbidden`. null when separated.
 */
function separationRefusal(env, { address, file = null, io = {}, forbidden = [] }) {
  const fsImpl = io.fsImpl ?? fs;
  const fileId = (f) => { try { const s = fsImpl.statSync(f); return `${s.dev}:${s.ino}`; } catch { return null; } };
  const mine = file === null ? null : fileId(file);
  const me = address.toLowerCase();
  for (const name of SIBLING_KEY_VARS) {
    const src = describeKeySource(env, [name]);
    if (!src) continue;
    if (src.kind === "file" && file !== null) {
      const other = String(env[name]).trim();
      if (path.resolve(other) === path.resolve(file) || (mine !== null && fileId(other) === mine)) return refuse(R.ATLAS_KEY_REUSED, name);
    }
    let addr;
    try { addr = loadSignerFromSource(env, src, io).address; } catch { return refuse(R.KEY_SEPARATION_UNPROVEN, name); }
    if (addr.toLowerCase() === me) return refuse(R.ATLAS_KEY_REUSED, name);
  }
  if (forbidden.some((a) => String(a).toLowerCase() === me)) return refuse(R.ATLAS_KEY_REUSED, "forbiddenAddresses");
  return null;
}

/**
 * Load the dedicated Atlas solver key: KEEPER_ATLAS_SOLVER_PRIVATE_KEY_FILE only (no inline form), read through the signer's
 * readPrivateKeyFile rules. Refused when it is the funds key, the Flashbots reputation key or a shared key (same path, hard
 * link or same address), when any of those is configured but cannot be read to prove the difference, or when its address is
 * in forbiddenAddresses (e.g. the solver contract's owner / treasury). Gated: nothing is read unless both flags are 1.
 * Returns { ok, signer } where `signer` is an opaque frozen handle ({ address } only); signSolverOperation signs only with a
 * handle from here and repeats the separation checks against its own env at signing time.
 */
export function loadAtlasSolverSigner(env = process.env, { fsImpl = fs, platform, uid, forbiddenAddresses = [] } = {}) {
  const gate = atlasSigningGate(env);
  if (!gate.ok) return gate;
  const file = String(env[ENV_SOLVER_KEY_FILE] ?? "").trim();
  if (file === "") return refuse(R.NO_ATLAS_KEY, ENV_SOLVER_KEY_FILE);
  const io = Object.freeze({ fsImpl, ...(platform ? { platform } : {}), ...(uid !== undefined ? { uid } : {}) });
  let key;
  try { key = loadAtlasKey(env, io); } catch (e) { return refuse(R.ATLAS_KEY_REFUSED, e?.code); }
  const { inner } = key;
  const forbidden = Object.freeze([...forbiddenAddresses].map((a) => String(a)));
  const sep = separationRefusal(env, { address: inner.address, file, io, forbidden });
  if (sep) return sep;
  const handle = Object.freeze({ address: inner.address });
  ATLAS_SIGNERS.set(handle, Object.freeze({ inner, address: inner.address, file: path.resolve(file), fileId: key.id, io, forbidden }));
  return Object.freeze({ ok: true, signer: handle });
}

/** null when `signer` is a loader handle whose key is still separated under `env` and equals op.from, else the refusal. */
function signerRefusal(signer, env, from) {
  const rec = signer !== null && typeof signer === "object" ? ATLAS_SIGNERS.get(signer) : undefined;
  if (rec === undefined) {
    // not from the loader: never signs; name the reuse when it is a configured sibling key's address
    let address = null;
    try { address = typeof signer?.address === "string" && ADDR_RE.test(signer.address) ? signer.address : null; } catch { address = null; }
    const sep = address === null ? null : separationRefusal(env, { address });
    return sep ?? refuse(R.ATLAS_SIGNER_UNVERIFIED, "signer not produced by loadAtlasSolverSigner");
  }
  const file = String(env?.[ENV_SOLVER_KEY_FILE] ?? "").trim();
  if (file === "") return refuse(R.NO_ATLAS_KEY, ENV_SOLVER_KEY_FILE);
  if (path.resolve(file) !== rec.file) return refuse(R.ATLAS_SIGNER_UNVERIFIED, `${ENV_SOLVER_KEY_FILE} changed since the key was loaded`);
  // The file at that path must still be the file that was loaded and still hold the loaded key: a key file that was removed,
  // replaced (another file at the same path, even one with the same key) or rewritten (same file, another key) stops this
  // handle from signing. One fresh read gives both facts from the same open descriptor (loadAtlasKey), compared with the
  // descriptor the key was loaded from. The key in memory is only used while the file proves it (reload to sign again).
  let current;
  try { current = loadAtlasKey(env, rec.io); } catch (e) { return refuse(R.ATLAS_KEY_REFUSED, e?.code); }
  if (rec.fileId === null || current.id !== rec.fileId) return refuse(R.ATLAS_SIGNER_UNVERIFIED, "key file is not the file the key was loaded from");
  if (current.inner.address.toLowerCase() !== rec.address.toLowerCase()) return refuse(R.ATLAS_SIGNER_UNVERIFIED, "key file holds another key than the one loaded");
  const sep = separationRefusal(env, rec);
  if (sep) return sep;
  return rec.address.toLowerCase() === String(from).toLowerCase() ? null : refuse(R.FROM_NOT_SIGNER);
}

const recovers = (digest, sigHex, want) => {
  const sig = hexToBytes(sigHex);
  try {
    return recoverAddress(hexToBytes(digest), { r: BigInt(`0x${sigHex.slice(2, 66)}`), s: BigInt(`0x${sigHex.slice(66, 130)}`), yParity: sig[64] - 27 })
      .toLowerCase() === want.toLowerCase();
  } catch { return false; }
};

/**
 * Sign a built SolverOperation with the dedicated Atlas key: first the SolverAuth (ApexOevSolver domain), whose signature goes
 * into solverOp.data, then the Atlas op over that final data (65-byte r || s || v, v = 27 + yParity, low-s; the signer
 * self-verifies and both signatures are recovered to op.from). Before either signature it re-validates everything it signs:
 *   - both flags; chainId and the pinned domains; now < validUntil <= now + 120 s against the SIGNING clock
 *   - every pin/constant rule on op + auth (to, control, value 0, gas <= pin, selector, minNet > 0, bid > 0, auth maxBid == bid,
 *     bid token, addresses incl. EIP-55, solver / executionEnvironment distinct), data == encode(auth), both digests re-derived
 *   - the caller's bid cap `maxBid` (required); when given, a lower on-chain `solverGasLimit`, `headBlock` (deadline > head) and
 *     the P6 `auction` (userOpHash, maxFeePerGas, deadline <= the auction's)
 *   - first of all, the signer: only a loadAtlasSolverSigner handle (ATLAS_SIGNER_UNVERIFIED otherwise; ATLAS_KEY_REUSED when its address is
 *     a configured sibling key), its key file still the same path, same file and same key as when it was loaded (a removed, replaced
 *     or rewritten key file stops signing), separation re-proven against `env`, and op.from == its address.
 */
export function signSolverOperation(built, { signer, chainId, nowSec, maxBid, env = process.env, domain = null, solverGasLimit = null,
  headBlock = null, auction = null } = {}) {
  const gate = atlasSigningGate(env);
  if (!gate.ok) return gate;
  if (!built || built.ok !== true || !built.op || !built.auth || built.authSigned !== false) return refuse(R.BAD_AUCTION, "not a built SolverOperation");
  const { auth, op } = built;
  const who = signerRefusal(signer, env, op.from);      // identity first: a signer that is not the dedicated key signs nothing
  if (who) return who;
  if (Number(chainId) !== built.chainId) return refuse(R.CHAIN_MISMATCH, `${chainId} != ${built.chainId}`);
  const pin = ATLAS_PINS[String(built.chainId)];
  if (!pin) return refuse(R.CHAIN_NOT_PINNED, built.chainId);
  if (!isU256(nowSec)) return refuse(R.BAD_FIELD, "nowSec");
  if (!isU256(auth.validUntil) || auth.validUntil <= nowSec) return refuse(R.AUTH_EXPIRED, `${auth.validUntil} <= now ${nowSec}`);
  if (auth.validUntil > nowSec + AUTH_TTL_MAX_SEC) return refuse(R.AUTH_TTL_TOO_LONG, `${auth.validUntil} > now ${nowSec} + ${AUTH_TTL_MAX_SEC}`);
  const bad = signedFieldsRefusal(op, auth, pin);
  if (bad) return bad;
  if (!isU256(maxBid) || op.bidAmount > maxBid) return refuse(R.BID_OVER_MAX, `${op.bidAmount} > ${maxBid}`);
  if (solverGasLimit !== null && (!isU256(solverGasLimit) || op.gas > solverGasLimit)) return refuse(R.GAS_OVER_SOLVER_LIMIT, `${op.gas} > ${solverGasLimit}`);
  if (headBlock !== null && op.deadline <= BigInt(headBlock)) return refuse(R.STALE_DEADLINE, `${op.deadline} <= head ${headBlock}`);
  if (auction !== null) {
    if (auction?.ok !== true || Number(auction.chainId) !== built.chainId || String(auction.userOpHash).toLowerCase() !== op.userOpHash.toLowerCase()) {
      return refuse(R.BAD_AUCTION, "auction != op");
    }
    if (auction.maxFeePerGas !== op.maxFeePerGas) return refuse(R.MAX_FEE_MISMATCH, `${op.maxFeePerGas} != user ${auction.maxFeePerGas}`);
    if (!isU256(auction.deadline) || op.deadline > auction.deadline) return refuse(R.DEADLINE_AFTER_AUCTION, `${op.deadline} > ${auction.deadline}`);
  }
  const h = solverOpDigest(op, { chainId: built.chainId, domain });
  if (!h.ok) return h;
  const authDigest = solverAuthDigest(auth, { chainId: built.chainId, solver: op.solver });
  if (h.digest !== built.digest || authDigest !== built.authDigest) return refuse(R.DIGEST_MISMATCH);
  const key = ATLAS_SIGNERS.get(signer).inner;
  const authSignature = signatureToHex(key.signDigest(hexToBytes(authDigest)));
  const final = { ...op, data: encodeSolverOpData(auth, authSignature) };
  const f = solverOpDigest(final, { chainId: built.chainId, domain });
  if (!f.ok) return f;
  const signature = signatureToHex(key.signDigest(hexToBytes(f.digest)));
  if (!recovers(authDigest, authSignature, op.from) || !recovers(f.digest, signature, op.from)) return refuse(R.FROM_NOT_SIGNER, "recovery");
  return Object.freeze({ ok: true, chainId: built.chainId, authDigest, authSignature, digest: f.digest, op: Object.freeze({ ...final, signature }) });
}

/**
 * The read-only Atlas result query (P6 buildResultQuery) with a real EIP-55 check of solverOperationFrom: the FastLane API
 * matches the checksummed address, so a lower-case or mis-checksummed `from` is refused NOT_CHECKSUMMED, not sent.
 */
export function buildAtlasResultQuery(params) {
  return buildResultQuery(params, { toChecksumAddress });
}
