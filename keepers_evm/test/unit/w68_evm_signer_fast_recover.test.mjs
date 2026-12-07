/**
 * W68 fast-recover (Lane B): the comb / GLV / Strauss secp256k1 in evm_live_signer.mjs must be bit-for-bit the
 * pre-W68 implementation. `ref*` below is that implementation (BigInt Jacobian, 4-bit window, generic `%`, powMod
 * square root) kept verbatim as the oracle. Offline; ethers is only an optional third opinion.
 *   APEX_SECP_PARITY_N=10000 node --test keepers_evm/test/unit/w68_evm_signer_fast_recover.test.mjs   (full property run)
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { pathToFileURL } from "node:url";
import * as S from "../../evm_live_signer.mjs";

const { P, N, HALF_N, GX, GY } = S.SECP256K1;
const PARITY_N = Math.max(1, Number(process.env.APEX_SECP_PARITY_N) || 48);
let ethers = null;
try {
  if (process.env.APEX_ETHERS_MODULE) ethers = await import(pathToFileURL(process.env.APEX_ETHERS_MODULE).href);
} catch {
  ethers = null;
}

// ---- reference: the pre-W68 implementation ------------------------------------------------------------------
const mP = (a) => ((a % P) + P) % P;
const mN = (a) => ((a % N) + N) % N;
function refInv(a, m) {
  let r0 = ((a % m) + m) % m;
  if (r0 === 0n) throw Object.assign(new Error("zero"), { code: "NOT_INVERTIBLE" });
  let r1 = m, s0 = 1n, s1 = 0n;
  while (r1 !== 0n) {
    const q = r0 / r1;
    [r0, r1] = [r1, r0 - q * r1];
    [s0, s1] = [s1, s0 - q * s1];
  }
  return ((s0 % m) + m) % m;
}
function refPow(b, e, m) {
  let r = 1n;
  b = ((b % m) + m) % m;
  for (; e > 0n; e >>= 1n) {
    if (e & 1n) r = (r * b) % m;
    b = (b * b) % m;
  }
  return r;
}
const INF = { x: 0n, y: 1n, z: 0n };
function refDbl(p) {
  if (p.z === 0n || p.y === 0n) return INF;
  const a = mP(p.x * p.x), b = mP(p.y * p.y), c = mP(b * b), t = p.x + b;
  const d = mP(2n * (t * t - a - c)), e = mP(3n * a), f = mP(e * e), x3 = mP(f - 2n * d);
  return { x: x3, y: mP(e * (d - x3) - 8n * c), z: mP(2n * p.y * p.z) };
}
function refAdd(p, q) {
  if (p.z === 0n) return q;
  if (q.z === 0n) return p;
  const z1z1 = mP(p.z * p.z), z2z2 = mP(q.z * q.z), u1 = mP(p.x * z2z2), u2 = mP(q.x * z1z1);
  const s1 = mP(p.y * q.z * z2z2), s2 = mP(q.y * p.z * z1z1), h = mP(u2 - u1), rr = mP(2n * (s2 - s1));
  if (h === 0n) return rr === 0n ? refDbl(p) : INF;
  const i = mP(4n * h * h), j = mP(h * i), v = mP(u1 * i), x3 = mP(rr * rr - j - 2n * v), zs = p.z + q.z;
  return { x: x3, y: mP(rr * (v - x3) - 2n * s1 * j), z: mP((zs * zs - z1z1 - z2z2) * h) };
}
function refAffine(p) {
  if (p.z === 0n) return null;
  const zi = refInv(p.z, P), zi2 = mP(zi * zi);
  return { x: mP(p.x * zi2), y: mP(p.y * zi2 * zi) };
}
function refMul(aff, k) {
  const base = { ...aff, z: 1n }, t = [INF, base];
  for (let i = 2; i < 16; i++) t.push(refAdd(t[i - 1], base));
  let acc = INF;
  for (let sh = 252n; sh >= 0n; sh -= 4n) {
    if (acc.z !== 0n) acc = refDbl(refDbl(refDbl(refDbl(acc))));
    const nib = Number((k >> sh) & 0xfn);
    if (nib) acc = refAdd(acc, t[nib]);
  }
  return acc;
}
const refPub = (d) => refAffine(refMul({ x: GX, y: GY }, d));
const pub64 = (pt) => S.concatBytes(S.bigintToBytes(pt.x, 32), S.bigintToBytes(pt.y, 32));
const refAddressOf = (d) => S.addressFromPublicKey(pub64(refPub(d)));
const hmac = (k, ...m) => {
  const h = crypto.createHmac("sha256", Buffer.from(k));
  for (const x of m) h.update(Buffer.from(x));
  return new Uint8Array(h.digest());
};
function refSign(digest, d) {
  const z = mN(S.bytesToBigInt(digest)), x = S.bigintToBytes(d, 32), h1 = S.bigintToBytes(z, 32);
  let v = new Uint8Array(32).fill(1), k = new Uint8Array(32);
  k = hmac(k, v, [0], x, h1); v = hmac(k, v); k = hmac(k, v, [1], x, h1); v = hmac(k, v);
  for (;;) {
    v = hmac(k, v);
    const kk = S.bytesToBigInt(v);
    if (kk >= 1n && kk < N) {
      const R = refAffine(refMul({ x: GX, y: GY }, kk));
      const r = mN(R.x);
      let s = mN(refInv(kk, N) * mN(z + r * d));
      if (r !== 0n && s !== 0n && R.x < N) {
        let yParity = Number(R.y & 1n);
        if (s > HALF_N) { s = N - s; yParity ^= 1; }
        return { r, s, yParity };
      }
    }
    k = hmac(k, v, [0]); v = hmac(k, v);
  }
}
function refRecoverAddress(digest, { r, s, yParity }) {
  const bad = (m) => Object.assign(new Error(m), { code: "BAD_SIGNATURE" });
  if (!(digest instanceof Uint8Array) || digest.length !== 32) throw Object.assign(new Error("digest"), { code: "BAD_DIGEST" });
  if (typeof r !== "bigint" || typeof s !== "bigint" || r <= 0n || r >= N || s <= 0n || s >= N) throw bad("r or s out of range");
  if (yParity !== 0 && yParity !== 1) throw bad("yParity must be 0 or 1");
  const alpha = mP(r * r * r + 7n);
  let y = refPow(alpha, (P + 1n) / 4n, P);
  if (mP(y * y) !== alpha) throw bad("r is not an x coordinate on the curve");
  if (Number(y & 1n) !== yParity) y = P - y;
  const z = mN(S.bytesToBigInt(digest)), rInv = refInv(r, N), u1 = mN(-z * rInv), u2 = mN(s * rInv);
  const q = refAffine(refAdd(u1 === 0n ? INF : refMul({ x: GX, y: GY }, u1), refMul({ x: r, y }, u2)));
  if (!q || mP(q.y * q.y - (q.x * q.x * q.x + 7n)) !== 0n) throw bad("recovered point is invalid");
  return S.addressFromPublicKey(pub64(q));
}
const outcome = (f) => {
  try {
    return `ok:${f()}`;
  } catch (e) {
    return `err:${e.code}:${String(e.message).replace(/^[A-Z0-9_]+: /, "")}`;
  }
};

// Deterministic pseudo-random stream (sha256 counter) so a failure reproduces.
let ctr = 0;
const rnd32 = () => new Uint8Array(crypto.createHash("sha256").update(`w68-fast-recover-${ctr++}`).digest());
const rndScalar = () => {
  for (;;) {
    const v = S.bytesToBigInt(rnd32());
    if (v > 0n && v < N) return v;
  }
};
const hexKey = (d) => `0x${d.toString(16).padStart(64, "0")}`;

// ---- fixed vectors ---------------------------------------------------------------------------------------------
test("standard secp256k1 RFC 6979 (SHA-256) vectors: byte-identical low-s signatures, recovered to the signer", () => {
  const vectors = [
    [1n, "Satoshi Nakamoto", "934b1ea10a4b3c1757e2b0c017d0b6143ce3c9a7e6a4a49860d7a6ab210ee3d8", "2442ce9d2b916064108014783e923ec36b49743e2ffa1c4496f01a512aafd9e5", 1],
    [1n, "All those moments will be lost in time, like tears in rain. Time to die...", "8600dbd41e348fe5c9465ab92d23e3db8b98b873beecd930736488696438cb6b", "547fe64427496db33bf66019dacbf0039c04199abb0122918601db38a72cfc21", 0],
    [N - 1n, "Satoshi Nakamoto", "fd567d121db66e382991534ada77a6bd3106f0a1098c231e47993447cd6af2d0", "6b39cd0eb1bc8603e159ef5c20a5c8ad685a45b06ce9bebed3f153d10d93bed5", 0],
    [0xf8b8af8ce3c7cca5e300d33939540c10d45ce001b8f252bfbc57ba0342904181n, "Alan Turing", "7063ae83e7f62bbb171798131b4a0564b956930092b33b07b395615d9ec7e15c", "58dfcc1e00a35e1572f366ffe34ba0fc47db1e7189759b9fb233c5b05ab388ea", 0],
  ];
  for (const [d, msg, r, s, yParity] of vectors) {
    const signer = S.createSigner(hexKey(d));
    const digest = new Uint8Array(crypto.createHash("sha256").update(msg).digest());
    const sig = signer.signDigest(digest);
    assert.deepEqual(sig, { r: BigInt(`0x${r}`), s: BigInt(`0x${s}`), yParity });
    assert.deepEqual(refSign(digest, d), sig);
    assert.equal(S.recoverAddress(digest, sig), signer.address);
    assert.equal(signer.address, refAddressOf(d));
    if (ethers) {
      const e = new ethers.SigningKey(hexKey(d)).sign(digest);
      assert.deepEqual([e.r, e.s, e.yParity], [`0x${r}`, `0x${s}`, yParity]);
    }
  }
});

test("comb edge scalars (digit 128 carries, top window, n - 1, lambda) derive the same public keys as the reference", () => {
  const LAMBDA = 0x5363ad4cc05c30e0a5261c028812645a122e22ea20816678df02967c1b23bd72n;
  const BETA = 0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501een;
  const edges = [1n, 2n, 3n, 127n, 128n, 129n, 255n, 256n, BigInt(`0x${"80".repeat(32)}`), BigInt(`0x${"7f".repeat(32)}`),
    BigInt(`0x${"ff".repeat(16)}`), 1n << 255n, (1n << 255n) - 1n, (1n << 128n), N - 1n, N - 2n, HALF_N, HALF_N + 1n, LAMBDA, BigInt(`0x${"81".repeat(32)}`)];
  for (const d of edges) {
    assert.equal(S.bytesToHex(S.publicKeyFromPrivate(d)), S.bytesToHex(pub64(refPub(d))), `d = ${d.toString(16)}`);
  }
  assert.equal(S.bytesToHex(S.publicKeyFromPrivate(N - 1n)), S.bytesToHex(pub64({ x: GX, y: P - GY })));
  assert.equal(S.bytesToHex(S.publicKeyFromPrivate(LAMBDA)), S.bytesToHex(pub64({ x: (BETA * GX) % P, y: GY })));
  for (const bad of [0n, N, N + 1n, -1n, 1]) assert.throws(() => S.publicKeyFromPrivate(bad), /BAD_SCALAR/);
});

// ---- property parity ------------------------------------------------------------------------------------------
test(`property: ${PARITY_N} random keys x messages sign and recover bit-for-bit like the reference`, () => {
  for (let i = 0; i < PARITY_N; i++) {
    const d = rndScalar();
    const digest = rnd32();
    const signer = S.createSigner(hexKey(d));
    const sig = signer.signDigest(digest);
    assert.deepEqual(sig, refSign(digest, d), `sign parity #${i}`);
    assert.ok(sig.s <= HALF_N && (sig.yParity === 0 || sig.yParity === 1));
    assert.equal(signer.address, refAddressOf(d));
    assert.equal(S.recoverAddress(digest, sig), signer.address, `recover #${i}`);
    const flipped = { ...sig, yParity: 1 - sig.yParity };
    assert.equal(outcome(() => S.recoverAddress(digest, flipped)), outcome(() => refRecoverAddress(digest, flipped)));
    const other = rnd32();
    assert.equal(outcome(() => S.recoverAddress(other, sig)), outcome(() => refRecoverAddress(other, sig)));
  }
});

test("property: arbitrary (r, s, yParity) triples recover (or refuse) exactly like the reference", () => {
  for (let i = 0; i < Math.max(64, PARITY_N); i++) {
    const sig = { r: rndScalar(), s: rndScalar(), yParity: i & 1 };
    const digest = rnd32();
    assert.equal(outcome(() => S.recoverAddress(digest, sig)), outcome(() => refRecoverAddress(digest, sig)), `#${i}`);
  }
});

test("crafted u1 / u2 edge scalars (GLV split boundaries, u1 = 0, point at infinity) recover like the reference", () => {
  const LAMBDA = 0x5363ad4cc05c30e0a5261c028812645a122e22ea20816678df02967c1b23bd72n;
  const r = GX; // R = G or -G depending on yParity
  const rInv = refInv(r, N);
  const targets = [1n, 2n, 3n, N - 1n, N - 2n, LAMBDA, N - LAMBDA, 1n << 128n, (1n << 128n) - 1n, (1n << 128n) + 1n, N - (1n << 128n),
    HALF_N, HALF_N + 1n, 0x3086d221a7d46bcde86c90e49284eb15n, 0x114ca50f7a8e2f3f657c1108d9d44cfd8n, 0xe4437ed6010e88286f547fa90abfe4c3n];
  for (const u2 of targets) {
    for (const u1 of [0n, 1n, N - 1n, u2, N - u2, LAMBDA]) {
      for (const yParity of [0, 1]) {
        const s = mN(u2 * r); // u2 = s / r
        const z = mN(-u1 * r); // u1 = -z / r
        const digest = S.bigintToBytes(z, 32);
        const sig = { r, s, yParity };
        assert.equal(outcome(() => S.recoverAddress(digest, sig)), outcome(() => refRecoverAddress(digest, sig)), `u1=${u1} u2=${u2} v=${yParity}`);
      }
    }
  }
  // u1 * G + u2 * G = infinity: refused as an invalid recovered point by both
  const s = 12345n;
  const inf = { r: GX, s, yParity: Number(GY & 1n) };
  const z = S.bigintToBytes(s, 32);
  assert.equal(outcome(() => S.recoverAddress(z, inf)), "err:BAD_SIGNATURE:recovered point is invalid");
  assert.equal(outcome(() => refRecoverAddress(z, inf)), "err:BAD_SIGNATURE:recovered point is invalid");
});

// ---- rejection behavior ---------------------------------------------------------------------------------------
test("malformed signatures and raw transactions are refused with the same code and message as before", () => {
  const signer = S.createSigner(`0x${"11".repeat(32)}`);
  const dg = new Uint8Array(32).fill(9);
  const good = signer.signDigest(dg);
  let nonX = 1n;
  while (mP(refPow(mP(nonX ** 3n + 7n), (P + 1n) / 4n, P) ** 2n) === mP(nonX ** 3n + 7n)) nonX++;
  const sigCases = {
    good, flipV: { ...good, yParity: 1 - good.yParity }, highS: { ...good, s: N - good.s, yParity: 1 - good.yParity },
    r0: { ...good, r: 0n }, s0: { ...good, s: 0n }, rN: { ...good, r: N }, sN: { ...good, s: N }, rP: { ...good, r: P + 5n }, sNeg: { ...good, s: -1n },
    v2: { ...good, yParity: 2 }, vNeg: { ...good, yParity: -1 }, vStr: { ...good, yParity: "0" }, vTrue: { ...good, yParity: true },
    rNumber: { ...good, r: 5 }, rNotX: { ...good, r: nonX },
  };
  for (const [name, sig] of Object.entries(sigCases)) {
    assert.equal(outcome(() => S.recoverAddress(dg, sig)), outcome(() => refRecoverAddress(dg, sig)), name);
  }
  assert.match(outcome(() => S.recoverAddress(new Uint8Array(31), good)), /^err:BAD_DIGEST:/);
  assert.match(outcome(() => S.recoverAddress(Array(32).fill(0), good)), /^err:BAD_DIGEST:/);
  assert.match(outcome(() => signer.signDigest(new Uint8Array(31))), /^err:BAD_DIGEST:/);

  const tx = { chainId: 1, nonce: 3, maxPriorityFeePerGas: 1n, maxFeePerGas: 2n, gasLimit: 21000n, to: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
    value: 1n, data: "0x", accessList: [{ address: "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", storageKeys: [`0x${"01".repeat(32)}`] }] };
  const st = signer.signEip1559(tx);
  const f = S.rlpDecode(`0x${st.rawTx.slice(4)}`);
  const enc = (ff) => S.bytesToHex(S.concatBytes(Uint8Array.of(2), S.rlpEncode(ff)));
  const B = (n) => S.bigintToBytes(n);
  const mut = (i, v) => enc(Object.assign(f.slice(), { [i]: v }));
  const flipV = B(BigInt(1 - Number(S.bytesToBigInt(f[9]))));
  const raws = {
    good: [st.rawTx, `ok:${signer.address}`], highS: [enc([...f.slice(0, 9), flipV, f[10], B(N - S.bytesToBigInt(f[11]))]), "err:HIGH_S:signature s is above n/2"],
    sHalfNPlus1: [mut(11, B(HALF_N + 1n)), "err:HIGH_S:signature s is above n/2"],
    v2: [mut(9, B(2n)), "err:NOT_TYPE2:yParity must be 0 or 1"], vLeadingZero: [mut(9, Uint8Array.of(0, 1)), "err:NOT_TYPE2:yParity has a leading zero"],
    r0: [mut(10, B(0n)), "err:BAD_SIGNATURE:r or s out of range"], s0: [mut(11, B(0n)), "err:BAD_SIGNATURE:r or s out of range"],
    rN: [mut(10, B(N)), "err:BAD_SIGNATURE:r or s out of range"], rLeadingZero: [mut(10, S.concatBytes(Uint8Array.of(0), f[10])), "err:NOT_TYPE2:r has a leading zero"],
    rNotX: [mut(10, B(nonX)), "err:BAD_SIGNATURE:r is not an x coordinate on the curve"],
    fields11: [enc(f.slice(0, 11)), "err:NOT_TYPE2:type-2 payload must have 12 fields"], fields13: [enc([...f, B(1n)]), "err:NOT_TYPE2:type-2 payload must have 12 fields"],
    type1: [`0x01${st.rawTx.slice(4)}`, "err:NOT_TYPE2:not an EIP-1559 type-2 transaction"], trailing: [`${st.rawTx}00`, "err:RLP_MALFORMED:trailing bytes"],
    toShort: [mut(5, f[5].subarray(1)), "err:NOT_TYPE2:to must be 20 bytes"], accessListNotList: [mut(8, B(1n)), "err:NOT_TYPE2:accessList must be a list"],
    gasTooLow: [mut(4, B(20999n)), "err:BAD_TX_FIELD:gasLimit out of range"], empty: ["0x", "err:NOT_TYPE2:not an EIP-1559 type-2 transaction"],
  };
  for (const [name, [raw, want]] of Object.entries(raws)) {
    assert.equal(outcome(() => S.parseSignedEip1559(raw).from), want, name);
  }
  // a flipped yParity is a valid signature from someone else: parsed, but never the signer
  assert.notEqual(S.parseSignedEip1559(mut(9, flipV)).from, signer.address);
  const personal = signer.signPersonalMessage("hello");
  assert.equal(S.recoverPersonalMessageSigner("hello", personal), signer.address);
  assert.match(outcome(() => S.recoverPersonalMessageSigner("hello", `${personal.slice(0, -2)}1d`)), /^err:BAD_SIGNATURE:yParity must be 0 or 1/);
  assert.match(outcome(() => S.recoverPersonalMessageSigner("hello", personal.slice(0, -2))), /^err:BAD_SIGNATURE:personal signatures are 65 bytes/);
  const hdr = S.flashbotsSignatureHeader(signer, '{"a":1}');
  assert.equal(S.verifyFlashbotsSignatureHeader(hdr, '{"a":1}'), signer.address);
  assert.equal(S.verifyFlashbotsSignatureHeader(hdr, '{"a":2}'), null);
  assert.equal(S.verifyFlashbotsSignatureHeader(`${hdr.slice(0, 43)}${"0".repeat(130)}`, '{"a":1}'), null);
});

test("signEip1559 (single recovery + byte-bound round trip) serializes exactly like sign-hash + serialize + parse", () => {
  const signer = S.createSigner(`0x${"4c".repeat(32)}`);
  const d = BigInt(`0x${"4c".repeat(32)}`);
  for (let i = 0; i < Math.max(24, Math.min(PARITY_N, 400)); i++) {
    const tx = {
      chainId: [1, 8453, 10, 42161][i % 4], nonce: i * 7919, maxPriorityFeePerGas: BigInt(i) * 10n ** 8n, maxFeePerGas: 10n ** 9n * BigInt(i + 1) + BigInt(i) * 10n ** 8n,
      gasLimit: 21000n + BigInt(i) * 997n, to: S.toChecksumAddress(S.bytesToHex(rnd32().subarray(0, 20))), value: S.bytesToBigInt(rnd32().subarray(0, i % 33)),
      data: S.bytesToHex(new Uint8Array(i * 13).fill(i & 0xff)),
      accessList: i % 3 ? [] : [{ address: S.bytesToHex(rnd32().subarray(0, 20)), storageKeys: [S.bytesToHex(rnd32())] }],
    };
    const out = signer.signEip1559(tx);
    const sig = refSign(S.eip1559SigningHash(tx), d);
    assert.deepEqual(out.signature, sig);
    assert.equal(out.rawTx, S.bytesToHex(S.serializeSignedEip1559(tx, sig)));
    assert.equal(out.txHash, S.keccak256Hex(out.rawTx));
    const parsed = S.parseSignedEip1559(out.rawTx);
    assert.equal(parsed.from, signer.address);
    assert.deepEqual(parsed.tx, out.tx);
    if (ethers && i < 8) assert.equal(ethers.Transaction.from(out.rawTx).from, signer.address);
  }
});
