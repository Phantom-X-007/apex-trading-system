/**
 * APEX OEV P2 (Lane B) — pure secp256k1 public-key recovery with the EVM ecrecover precompile's (0x01) rules, so the
 * OEV evaluator can check an OCR report's signatures against the signer set read at the pin. VERIFICATION ONLY: no
 * private key, no signing, no randomness, no I/O; it works on public data, so it is not constant time.
 * ecrecoverAddress(digest, v, r, s) -> the lower-case signer address, or null exactly where the precompile returns no
 * address (Solidity then yields address(0)): v not 27 / 28, r or s outside [1, n - 1], r not an x on the curve, or
 * the recovered point at infinity. Q = r^-1 (s R - e G), e = the digest as an integer (mod n), R = (r, y) with y's
 * parity v - 27; address = keccak256(Q.x || Q.y)[12:].
 */
import { keccak256 } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";

const P = BigInt(`0xffffffffffffffffffffffffffffffff${"fffffffffffffffffffffffefffffc2f"}`);
const N = BigInt(`0xfffffffffffffffffffffffffffffffe${"baaedce6af48a03bbfd25e8cd0364141"}`);
const G = [BigInt(`0x79be667ef9dcbbac55a06295ce870b07${"029bfcdb2dce28d959f2815b16f81798"}`), BigInt(`0x483ada7726a3c4655da4fbfc0e1108a8${"fd17b448a68554199c47d08ffb10d4b8"}`), 1n];
const INF = [0n, 1n, 0n];
const mod = (a, m) => ((a % m) + m) % m;
const pow = (b, e, m) => {
  let r = 1n;
  for (let x = mod(b, m); e > 0n; e >>= 1n, x = (x * x) % m) if (e & 1n) r = (r * x) % m;
  return r;
};
const inv = (a, m) => pow(a, m - 2n, m); // m prime
// Jacobian coordinates [X, Y, Z] (x = X / Z^2, y = Y / Z^3), Z = 0 is the point at infinity; curve a = 0
function dbl([X, Y, Z]) {
  if (Z === 0n || Y === 0n) return INF;
  const YY = (Y * Y) % P;
  const S = (4n * X * YY) % P;
  const M = (3n * X * X) % P;
  const X3 = mod(M * M - 2n * S, P);
  return [X3, mod(M * (S - X3) - 8n * YY * YY, P), (2n * Y * Z) % P];
}
function add(a, b) {
  if (a[2] === 0n) return b;
  if (b[2] === 0n) return a;
  const [Z1Z1, Z2Z2] = [(a[2] * a[2]) % P, (b[2] * b[2]) % P];
  const [U1, U2] = [(a[0] * Z2Z2) % P, (b[0] * Z1Z1) % P];
  const [S1, S2] = [(a[1] * b[2] * Z2Z2) % P, (b[1] * a[2] * Z1Z1) % P];
  const [H, R] = [mod(U2 - U1, P), mod(S2 - S1, P)];
  if (H === 0n) return R === 0n ? dbl(a) : INF;
  const HH = (H * H) % P;
  const HHH = (H * HH) % P;
  const V = (U1 * HH) % P;
  const X3 = mod(R * R - HHH - 2n * V, P);
  return [X3, mod(R * (V - X3) - S1 * HHH, P), (H * a[2] * b[2]) % P];
}
/** a x A + b x B in one pass over the bits (Shamir's trick: one doubling chain for both scalars). */
function mul2(a, A, b, B) {
  const AB = add(A, B);
  let r = INF;
  for (let i = 255n; i >= 0n; i--) {
    r = dbl(r);
    const [x, y] = [(a >> i) & 1n, (b >> i) & 1n];
    if (x || y) r = add(r, x && y ? AB : x ? A : B);
  }
  return r;
}
const word = (v) => v.toString(16).padStart(64, "0");

/**
 * digest, r, s: bigint (digest any 256-bit value); v: exactly 27 or 28, as a number or a bigint. Pure and total: any other
 * type or value of any argument is null, never a throw and never a conversion (a string "27", [27], 27.5, NaN, an object
 * with valueOf: all null).
 */
export function ecrecoverAddress(digest, v, r, s) {
  if (typeof digest !== "bigint" || typeof r !== "bigint" || typeof s !== "bigint" || digest < 0n || digest >> 256n) return null;
  if (v !== 27 && v !== 28 && v !== 27n && v !== 28n) return null; // strict equality: nothing is coerced
  const parity = v === 28 || v === 28n ? 1n : 0n;
  if (r < 1n || r >= N || s < 1n || s >= N) return null;
  const y2 = mod(r * r * r + 7n, P);
  let y = pow(y2, (P + 1n) / 4n, P);
  if ((y * y) % P !== y2) return null; // r is not the x of a curve point
  if ((y & 1n) !== parity) y = P - y;
  const ri = inv(r, N);
  const Q = mul2(mod(-digest * ri, N), G, (s * ri) % N, [r, y, 1n]);
  if (Q[2] === 0n) return null;
  const zi = inv(Q[2], P);
  const zi2 = (zi * zi) % P;
  const [x, yy] = [(Q[0] * zi2) % P, (Q[1] * zi2 * zi) % P];
  return `0x${keccak256(Buffer.from(word(x) + word(yy), "hex")).slice(-40)}`;
}
