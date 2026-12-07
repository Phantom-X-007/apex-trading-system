/**
 * W69 round 2 test fixture (not a test file): the on-chain facts the armed keeper's startup membership proof
 * (keeper_runner.verifyPegKeeperMembership) reads, answered by a mock chain. crvUSD.minter() -> factory,
 * factory.stablecoin() -> crvUSD, factory.n_collaterals() -> 1, factory.controllers(0) -> controller,
 * controller.monetary_policy() -> policy, policy.peg_keepers(i) -> the i-th listed PegKeeper (then the zero address),
 * PegKeeper.pool() -> its LP token. Selectors and addresses are stated here, not imported from the code under test.
 */
export const CRVUSD = "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e";
export const PK_FACTORY = "0xc9332fdcb1c491dcc683bae86fe3cb70360738bc";
export const PK_CONTROLLER = "0x00000000000000000000000000000000000c0c01";
export const PK_POLICY = "0x00000000000000000000000000000000000f0f01";
export const PK_SELECTORS = Object.freeze({
  minter: "0x07546172", // minter()
  stablecoin: "0xe9cbd822", // stablecoin()
  nCollaterals: "0x12397fa1", // n_collaterals()
  controllers: "0xe94b0dd2", // controllers(uint256)
  monetaryPolicy: "0xadfae4ce", // monetary_policy()
  pegKeepers: "0xf6235138", // peg_keepers(uint256)
  pool: "0x16f0115b", // pool()
});
const ZERO = "0x0000000000000000000000000000000000000000";
const wordOf = (a) => `0x${String(a).toLowerCase().replace(/^0x/, "").padStart(64, "0")}`;

/** The deterministic LP token of a test PegKeeper: its top byte flipped (non-zero, never the PegKeeper itself). */
export function lpTokenFor(address) {
  return `0x${(BigInt(address) ^ (0xe1n << 152n)).toString(16).padStart(40, "0")}`;
}

/**
 * Every PegKeeper made with pegKeeperRow() in this test process is listed by the mock monetary policy (the default
 * `pegKeepers` of live_harness.createMockEvm). A row written by hand is NOT listed: that is how a test injects one.
 */
export const LISTED_PEGKEEPERS = [];

/** A complete, valid PegKeeper pool row for `address` (lpTokenAddress = lpTokenFor(address)), registered as listed. */
export function pegKeeperRow(address, extra = {}) {
  const row = { address: String(address).toLowerCase(), lpTokenAddress: lpTokenFor(address), ...extra };
  if (!LISTED_PEGKEEPERS.some((r) => r.address === row.address)) LISTED_PEGKEEPERS.push({ address: row.address, lpTokenAddress: String(row.lpTokenAddress).toLowerCase() });
  return row;
}

/**
 * The 32-byte answer of one membership read, or null when the call is not one of them. `listed` is the policy's
 * PegKeeper list ({ address, lpTokenAddress }); `pools` (default: the same list) answers PegKeeper.pool().
 */
export function answerPegKeeperMembership({ to, data }, listed = LISTED_PEGKEEPERS, { pools = listed } = {}) {
  const t = String(to ?? "").toLowerCase();
  const d = String(data ?? "").toLowerCase();
  const sel = d.slice(0, 10);
  const arg = d.length >= 74 ? BigInt(`0x${d.slice(10, 74)}`) : null;
  if (t === CRVUSD && d === PK_SELECTORS.minter) return wordOf(PK_FACTORY);
  if (t === PK_FACTORY && d === PK_SELECTORS.stablecoin) return wordOf(CRVUSD);
  if (t === PK_FACTORY && d === PK_SELECTORS.nCollaterals) return wordOf("1");
  if (t === PK_FACTORY && sel === PK_SELECTORS.controllers && arg === 0n) return wordOf(PK_CONTROLLER);
  if (t === PK_CONTROLLER && d === PK_SELECTORS.monetaryPolicy) return wordOf(PK_POLICY);
  if (t === PK_POLICY && sel === PK_SELECTORS.pegKeepers && arg !== null) return wordOf(arg < BigInt(listed.length) ? listed[Number(arg)].address : ZERO);
  if (d === PK_SELECTORS.pool) {
    const hit = pools.find((r) => String(r.address).toLowerCase() === t);
    if (hit) return wordOf(hit.lpTokenAddress);
  }
  return null;
}
