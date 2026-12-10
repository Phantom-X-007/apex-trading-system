/**
 * Shared, pure ABI decoders for a Chainlink SVR oracle update (Lane B, read-only; no I/O, no keys, no network):
 *   forward(address to, bytes data)                                     selector 0x6fadcf72 (node operator forwarder)
 *   transmitSecondary(bytes32[3],bytes,bytes32[],bytes32[],bytes32)    selector 0xba0cb29e (SVR DualAggregator)
 *   report = abi.encode(uint32 observationsTimestamp, bytes32 rawObservers, int192[] observations, int192 juelsPerFeeCoin)
 * Moved here unchanged from svr_mevshare_listener.mjs (OEV P1, #835) so the Atlas client (OEV P6, #838) decodes the SAME
 * report with the SAME code. Default (lenient) mode is byte-for-byte the listener's behaviour. `strict: true` (the Atlas
 * client) adds the exact-encoding rules the on-chain aggregator applies, from smartcontractkit/libocr @ 7112dc75
 * contract2/OCR2Aggregator.sol: `_requireExpectedReportLength` (report.length == 5 * 32 + 32 * observations.length),
 * `_requireExpectedMsgDataLength` (calldata length == 4 + 10 * 32 + report.length + 64 * rs.length), `maxNumOracles` = 31
 * ("num observations out of bounds"), `rs.length == f + 1` (so >= 1) and the median `observations[length / 2]`; plus the
 * canonical head offsets (report 0x80; transmit 0xe0 / after the report / after rs; forward 0x40) and zero ABI padding.
 * Every violation throws AbiError (the caller maps it to its own named refusal); nothing else is ever thrown for bytes.
 */
export const SVR_FORWARD_SELECTOR = "0x6fadcf72";
export const SVR_TRANSMIT_SECONDARY_SELECTOR = "0xba0cb29e";
/** OCR2Aggregator.maxNumOracles: at most this many observations, signatures and observer indices (0..30). */
export const MAX_NUM_ORACLES = 31;

export class AbiError extends Error {}

// strict, bounds-checked ABI reads over a Buffer; any violation throws AbiError
export const u256 = (b, o) => {
  if (o + 32 > b.length) throw new AbiError("word out of bounds");
  return BigInt(`0x${b.toString("hex", o, o + 32)}`);
};
export const num = (b, o, max = b.length) => {
  const v = u256(b, o);
  if (v > BigInt(max)) throw new AbiError("length/offset out of range");
  return Number(v);
};
export const dyn = (b, base, head, elem = 1, maxLen = b.length) => { // bytes (elem 1) or a 32-byte-element array (elem 32)
  const at = base + num(b, base + head);
  const len = num(b, at, maxLen);
  if (at + 32 + elem * len > b.length) throw new AbiError("dynamic value out of bounds");
  return { at: at + 32, len, bytes: b.subarray(at + 32, at + 32 + elem * len) };
};
export const int192 = (b, o, what) => { // a two's-complement int192 word must be the sign extension of its low 192 bits
  const v = BigInt.asIntN(256, u256(b, o));
  if (BigInt.asIntN(192, v) !== v) throw new AbiError(`${what} outside int192`);
  return v;
};
/** The 4-byte selector of a call (lowercase 0x-hex), or null when shorter than 4 bytes. */
export const selectorOf = (b) => (b.length >= 4 ? `0x${b.toString("hex", 0, 4)}` : null);

const ceil32 = (n) => Math.ceil(n / 32) * 32;
const strictWord = (b, o, want, what) => { if (u256(b, o) !== BigInt(want)) throw new AbiError(`${what} not canonical`); };
const zeroTail = (b, from, what) => { for (let i = from; i < b.length; i++) if (b[i] !== 0) throw new AbiError(`${what} padding not zero`); };

/** forward(address to, bytes data) calldata (selector included, not checked here) -> {to (lowercase), inner (Buffer)}.
 * strict: data offset 0x40, zero padding, and nothing after the padded data. */
export function decodeForwardCall(cd, { strict = false } = {}) {
  const toWord = u256(cd, 4);
  if (toWord >> 160n) throw new AbiError("dirty address");
  const to = `0x${toWord.toString(16).padStart(40, "0")}`;
  const inner = dyn(cd, 4, 32).bytes;
  if (strict) {
    strictWord(cd, 36, 64, "forward data offset");
    const end = 4 + 96 + inner.length;
    if (cd.length !== 4 + 96 + ceil32(inner.length)) throw new AbiError(`forward calldata length ${cd.length} != ${4 + 96 + ceil32(inner.length)}`);
    zeroTail(cd, end, "forward data");
  }
  return { to, inner };
}

/** transmitSecondary calldata (selector included, not checked here) -> {report (Buffer), signatures}. Lenient: rs / ss
 * lengths agree and are <= 64. strict: 1..31 signatures, canonical offsets, zero padding and the aggregator's exact
 * calldata length (_requireExpectedMsgDataLength). */
export function decodeTransmitSecondary(inner, { strict = false } = {}) {
  const rs = dyn(inner, 4, 128, 32, 64);
  if (rs.len !== dyn(inner, 4, 160, 32, 64).len) throw new AbiError("rs/ss length mismatch");
  const rep = dyn(inner, 4, 96);
  if (strict) {
    if (rs.len < 1 || rs.len > MAX_NUM_ORACLES) throw new AbiError(`${rs.len} signatures (want 1..${MAX_NUM_ORACLES})`);
    const repOff = 224; const rsOff = repOff + 32 + ceil32(rep.len); const ssOff = rsOff + 32 + 32 * rs.len;
    strictWord(inner, 4 + 96, repOff, "report offset");
    strictWord(inner, 4 + 128, rsOff, "rs offset");
    strictWord(inner, 4 + 160, ssOff, "ss offset");
    const want = 4 + 10 * 32 + rep.len + 64 * rs.len;
    if (rep.len % 32 !== 0 || inner.length !== want) throw new AbiError(`transmit calldata length ${inner.length} != ${want}`);
    zeroTail(inner.subarray(0, 4 + rsOff), 4 + repOff + 32 + rep.len, "report");
  }
  return { report: rep.bytes, signatures: rs.len };
}

/** report bytes -> {unsorted: true} at the first descending pair (the listener's REPORT_OBSERVATIONS_UNSORTED), or
 * {observationsTimestamp, rawObservers (hex), observations (bigint[]), juelsPerFeeCoin}. Lenient: uint32 timestamp, int192
 * values, 1..maxObservations observations. strict: also offset 0x80, the exact length 160 + 32 * n, n <= 31, and each of the
 * n observer indices < 31. */
export function decodeMedianReport(rep, { maxObservations = 256, strict = false } = {}) {
  const ts = u256(rep, 0);
  if (ts >> 32n) throw new AbiError("observationsTimestamp > uint32");
  const juelsPerFeeCoin = int192(rep, 96, "juelsPerFeeCoin");
  const { at, len } = dyn(rep, 0, 64, 32, strict ? Math.min(maxObservations, MAX_NUM_ORACLES) : maxObservations);
  if (!len) throw new AbiError("no observations");
  const obs = [];
  for (let i = 0; i < len; i++) {
    const v = int192(rep, at + 32 * i, "observation");
    if (i && obs[i - 1] > v) return { unsorted: true, at: i }; // the aggregator reverts on unsorted input
    obs.push(v);
  }
  if (strict) {
    strictWord(rep, 64, 128, "observations offset");
    if (rep.length !== 160 + 32 * len) throw new AbiError(`report length ${rep.length} != ${160 + 32 * len}`);
    for (let i = 0; i < len; i++) if (rep[32 + i] >= MAX_NUM_ORACLES) throw new AbiError(`observer index ${rep[32 + i]} >= ${MAX_NUM_ORACLES}`);
  }
  return { unsorted: false, observationsTimestamp: Number(ts), rawObservers: rep.toString("hex", 32, 64), observations: obs, juelsPerFeeCoin };
}
