/**
 * Backrun-only bundle order (hard line 1), a JS port of `check_bundle_order` (I11) in apex/live/onchain_relay_transports.py.
 *
 * Every leg is classed from the SIGNED BYTES, never from a caller label such as `opportunityKind = "atomic_arb"`:
 * OURS (the signer recovered from the bytes is our sender / fee payer), FOREIGN (any other readable signer) or UNKNOWN
 * (signer unreadable). Fail closed, in this order:
 *   any UNKNOWN leg                         -> BUNDLE_SIGNER_UNRECOVERABLE
 *   no OURS leg                             -> BUNDLE_HAS_NO_OURS_LEG
 *   a FOREIGN leg after one of ours         -> BUNDLE_SANDWICH_SHAPE_REFUSED (it names a pool / contract an earlier leg of ours
 *                                              names) else BUNDLE_FOREIGN_TX_AFTER_OURS
 *   > MAX_UNLISTED_FOREIGN_LEGS (1) FOREIGN -> BUNDLE_TOO_MANY_FOREIGN_LEGS (a leg counts as listed only when EVERY signer it
 *     legs not fully on the allowlist          carries is on the owner's `foreignSignerAllowlist`; default empty)
 * Passes: [victim, ours...], [oracle update, ours...], all-ours bundles. Pure: no I/O, no network.
 */

import { bytesToBigInt, concatBytes, bigintToBytes, hexToBytes, keccak256, recoverAddress, rlpDecode, rlpEncode } from "./evm_live_signer.mjs";

export const LEG_OURS = "OURS";
export const LEG_FOREIGN = "FOREIGN";
export const LEG_UNKNOWN = "UNKNOWN";
export const MAX_UNLISTED_FOREIGN_LEGS = 1;
export const MAX_FOREIGN_SIGNER_ALLOWLIST = 32;

export class BundleOrderRefusal extends Error {
  constructor(code, detail = "") {
    super(`[${code}] ${detail}`.trim());
    this.name = "BundleOrderRefusal";
    this.code = code;
  }
}

/** `legs`: [{ role, touched: Set, signers: Set }] in bundle order. Throws BundleOrderRefusal unless the bundle is a backrun. */
export function checkBundleOrder(legs, { foreignAllowlist = new Set() } = {}) {
  const roles = legs.map((l) => l.role);
  if (roles.includes(LEG_UNKNOWN)) {
    throw new BundleOrderRefusal("BUNDLE_SIGNER_UNRECOVERABLE", `tx ${roles.indexOf(LEG_UNKNOWN)}: signer unreadable (fail closed)`);
  }
  if (!roles.includes(LEG_OURS)) throw new BundleOrderRefusal("BUNDLE_HAS_NO_OURS_LEG", "no tx is signed by the configured sender / fee payer");
  const seenOurs = new Set();
  let anyOurs = false;
  legs.forEach(({ role, touched }, j) => {
    if (role === LEG_OURS) {
      anyOurs = true;
      for (const a of touched) seenOurs.add(a);
    } else if (anyOurs) {
      if ([...touched].some((a) => seenOurs.has(a))) {
        throw new BundleOrderRefusal("BUNDLE_SANDWICH_SHAPE_REFUSED", `tx ${j} (not ours) follows ours on a shared pool/contract`);
      }
      throw new BundleOrderRefusal("BUNDLE_FOREIGN_TX_AFTER_OURS", `tx ${j} (not ours) follows ours; foreign txs must lead (backrun only)`);
    }
  });
  const unlisted = legs
    .map((l, j) => [l, j])
    .filter(([l]) => l.role === LEG_FOREIGN && !(l.signers.size > 0 && [...l.signers].every((s) => foreignAllowlist.has(s))))
    .map(([, j]) => j);
  if (unlisted.length > MAX_UNLISTED_FOREIGN_LEGS) {
    throw new BundleOrderRefusal("BUNDLE_TOO_MANY_FOREIGN_LEGS",
      `tx ${unlisted[MAX_UNLISTED_FOREIGN_LEGS]}: ${unlisted.length} foreign txs from unlisted signers; at most ${MAX_UNLISTED_FOREIGN_LEGS}`);
  }
  return { OURS: roles.filter((r) => r === LEG_OURS).length, FOREIGN: roles.filter((r) => r === LEG_FOREIGN).length, UNKNOWN: 0 };
}

/** Owner allowlist: at most 32 entries, each normalized by `normalize` (throws on a bad entry). */
export function signerAllowlist(values, normalize) {
  if (values === null || values === undefined) return new Set();
  if (!Array.isArray(values) || values.length > MAX_FOREIGN_SIGNER_ALLOWLIST) {
    throw new BundleOrderRefusal("FOREIGN_SIGNER_ALLOWLIST_INVALID", `an array of at most ${MAX_FOREIGN_SIGNER_ALLOWLIST} keys`);
  }
  return new Set(values.map((v) => normalize(v)));
}

const EVM_ADDR_RE = /^0x[0-9a-fA-F]{40}$/;
export function normalizeEvmAddress(value) {
  if (typeof value !== "string" || !EVM_ADDR_RE.test(value)) throw new BundleOrderRefusal("EVM_SIGNER_INVALID", "0x + 40 hex address");
  return value.toLowerCase();
}

// typed tx -> [field count, index of `to`, index of accessList]; yParity, r, s are always the last three fields
const EVM_TYPED_FIELDS = new Map([[0x01, [11, 4, 7]], [0x02, [12, 5, 8]], [0x04, [13, 5, 8]]]);
const addr20 = (b) => (b instanceof Uint8Array && b.length === 20 ? `0x${Buffer.from(b).toString("hex")}` : null);
const isBytes = (b) => b instanceof Uint8Array;

/** { sender: lowercase address recovered from the signature or null, touched: Set of to + access list + 7702 delegates }. */
export function evmTxSenderAndTouched(raw) {
  try {
    const data = hexToBytes(raw);
    let items;
    let recid;
    let unsigned;
    let to;
    let access = [];
    let auth = [];
    if (data[0] >= 0xc0) { // legacy: [nonce, gasPrice, gas, to, value, data, v, r, s]
      items = rlpDecode(data);
      if (!Array.isArray(items) || items.length !== 9 || !items.every(isBytes)) return { sender: null, touched: new Set() };
      const v = bytesToBigInt(items[6]);
      if (v === 27n || v === 28n) {
        recid = Number(v - 27n);
        unsigned = rlpEncode(items.slice(0, 6));
      } else if (v >= 35n) {
        recid = Number((v - 35n) % 2n);
        unsigned = rlpEncode([...items.slice(0, 6), bigintToBytes((v - 35n) / 2n), new Uint8Array(0), new Uint8Array(0)]);
      } else {
        return { sender: null, touched: new Set() };
      }
      to = items[3];
    } else {
      const spec = EVM_TYPED_FIELDS.get(data[0]);
      items = spec ? rlpDecode(data.subarray(1)) : null;
      if (!spec || !Array.isArray(items) || items.length !== spec[0] || !items.slice(-3).every(isBytes)) {
        return { sender: null, touched: new Set() };
      }
      recid = Number(bytesToBigInt(items[items.length - 3]));
      unsigned = concatBytes(data.subarray(0, 1), rlpEncode(items.slice(0, -3)));
      to = items[spec[1]];
      access = Array.isArray(items[spec[2]]) ? items[spec[2]] : [];
      auth = data[0] === 0x04 && Array.isArray(items[9]) ? items[9] : [];
    }
    const sig = { r: bytesToBigInt(items[items.length - 2]), s: bytesToBigInt(items[items.length - 1]), yParity: recid };
    const sender = recoverAddress(keccak256(unsigned), sig).toLowerCase();
    const named = [to, ...access.filter((e) => Array.isArray(e) && e.length).map((e) => e[0]),
      ...auth.filter((a) => Array.isArray(a) && a.length > 1).map((a) => a[1])];
    return { sender, touched: new Set(named.map(addr20).filter(Boolean)) };
  } catch {
    return { sender: null, touched: new Set() }; // any decode / recovery failure: the signer is unknown, never guessed
  }
}

/** Classify signed EVM raw txs against `ourAddress` and apply checkBundleOrder. Returns the role counts or throws. */
export function assertEvmBackrunBundle(rawTxs, { ourAddress, foreignSignerAllowlist = [] } = {}) {
  if (!Array.isArray(rawTxs) || rawTxs.length < 1) throw new BundleOrderRefusal("EVM_BUNDLE_TXS_INVALID", "a non-empty array of signed raw txs");
  const ours = normalizeEvmAddress(ourAddress);
  const allow = signerAllowlist(foreignSignerAllowlist, normalizeEvmAddress);
  const legs = rawTxs.map((raw) => {
    const { sender, touched } = evmTxSenderAndTouched(raw);
    const role = sender === null ? LEG_UNKNOWN : sender === ours ? LEG_OURS : LEG_FOREIGN;
    return { role, touched, signers: sender === null ? new Set() : new Set([sender]) };
  });
  return checkBundleOrder(legs, { foreignAllowlist: allow });
}
