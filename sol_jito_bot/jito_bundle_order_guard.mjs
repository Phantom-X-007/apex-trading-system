/**
 * Solana / Jito leg classification for the backrun-only bundle rule (`checkBundleOrder`, port of I11 in
 * apex/live/onchain_relay_transports.py). A leg is OURS when our fee payer is one of the tx's REQUIRED SIGNERS read from the
 * serialized message header (legacy or v0), FOREIGN for any other readable tx, UNKNOWN when the bytes do not parse.
 * Touched = writable static account keys. Pure: no I/O.
 */

import { BundleOrderRefusal, LEG_FOREIGN, LEG_OURS, LEG_UNKNOWN, checkBundleOrder, signerAllowlist } from "../keepers_evm/bundle_order_guard.mjs";
import { base58Encode, decodePubkey } from "./sol_live_tx_signer.mjs";

export const SOLANA_MAX_TX_BYTES = 1232;

function compactU16(data, offset) {
  let value = 0;
  for (let i = 0; i < 3; i++) {
    if (offset + i >= data.length) throw new RangeError("truncated compact-u16");
    const byte = data[offset + i];
    value |= (byte & 0x7f) << (7 * i);
    if (!(byte & 0x80)) return [value, offset + i + 1];
  }
  throw new RangeError("compact-u16 too long");
}

/** { signers: Set<base58>, writable: Set<base58> } from a signed serialized tx, or null when unreadable / unsigned. */
export function solanaTxSignersAndWritable(data) {
  try {
    if (!(data instanceof Uint8Array) || data.length < 1 || data.length > SOLANA_MAX_TX_BYTES) return null;
    const [count, sigStart] = compactU16(data, 0);
    if (count < 1 || data.length < sigStart + 64 * count + 3) return null;
    for (let i = 0; i < count; i++) {
      if (data.subarray(sigStart + 64 * i, sigStart + 64 * (i + 1)).every((b) => b === 0)) return null; // empty signature
    }
    let off = sigStart + 64 * count;
    if (data[off] & 0x80) { // versioned message prefix: only v0 is defined
      if (data[off] & 0x7f) return null;
      off += 1;
    }
    if (off + 3 > data.length) return null;
    const [nReq, nRoSigned, nRoUnsigned] = [data[off], data[off + 1], data[off + 2]];
    const [nKeys, keysAt] = compactU16(data, off + 3);
    if (nReq !== count || nReq > nKeys || nRoSigned > nReq || nRoUnsigned > nKeys - nReq || data.length < keysAt + 32 * nKeys) return null;
    const keys = Array.from({ length: nKeys }, (_, i) => base58Encode(data.subarray(keysAt + 32 * i, keysAt + 32 * (i + 1))));
    return {
      signers: new Set(keys.slice(0, nReq)),
      writable: new Set([...keys.slice(0, nReq - nRoSigned), ...keys.slice(nReq, nKeys - nRoUnsigned)]),
    };
  } catch {
    return null;
  }
}

function normalizePubkey(value) {
  try {
    return base58Encode(decodePubkey(value));
  } catch {
    throw new BundleOrderRefusal("SOLANA_SIGNER_INVALID", "a base58 32-byte public key");
  }
}

const B64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

/** Classify base64 bundle txs against our fee payer and apply checkBundleOrder. Returns role counts or throws BundleOrderRefusal. */
export function assertJitoBackrunBundle(txsBase64, { ourFeePayer, foreignSignerAllowlist = [] } = {}) {
  if (!Array.isArray(txsBase64) || txsBase64.length < 1) throw new BundleOrderRefusal("JITO_BUNDLE_TXS_INVALID", "a non-empty array");
  if (ourFeePayer === null || ourFeePayer === undefined) throw new BundleOrderRefusal("BUNDLE_SIGNER_NOT_CONFIGURED", "no fee payer to class legs by");
  const ours = normalizePubkey(ourFeePayer);
  const allow = signerAllowlist(foreignSignerAllowlist, normalizePubkey);
  const legs = txsBase64.map((t) => {
    const parsed = typeof t === "string" && B64_RE.test(t) && t.length % 4 === 0 ? solanaTxSignersAndWritable(new Uint8Array(Buffer.from(t, "base64"))) : null;
    if (parsed === null) return { role: LEG_UNKNOWN, touched: new Set(), signers: new Set() };
    return { role: parsed.signers.has(ours) ? LEG_OURS : LEG_FOREIGN, touched: parsed.writable, signers: parsed.signers };
  });
  return checkBundleOrder(legs, { foreignAllowlist: allow });
}
