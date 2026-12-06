import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";

const bytesFor = (label) => crypto.createHash("sha256").update(label).digest();
const pubkeyFor = (label) => S.base58Encode(bytesFor(label));
const ataFor = (owner, mint, tokenProgram) => S.getAssociatedTokenAddress({ owner, mint, tokenProgram });

function uncachedPda(seeds, programId) {
  for (let bump = 255; bump >= 0; bump -= 1) {
    try {
      return { address: S.createProgramAddress([...seeds, Buffer.from([bump])], programId), bump };
    } catch (error) {
      if (error.code !== "PDA_ON_CURVE") throw error;
    }
  }
  assert.fail("No valid bump");
}

test("cached PDA and ATA addresses match uncached derivation for deterministic random inputs", () => {
  for (let i = 0; i < 96; i += 1) {
    const programId = pubkeyFor(`program-${i}`);
    const seeds = [bytesFor(`seed-${i}`).subarray(0, i % 33), bytesFor(`second-seed-${i}`)];
    const expected = uncachedPda(seeds, programId);
    const first = S.findProgramAddress(seeds, programId);
    assert.deepEqual(first, expected);
    first.address = "caller mutation";
    first.bump = -1;
    assert.deepEqual(S.findProgramAddress(seeds.map((seed) => Uint8Array.from(seed)), programId), expected);

    const owner = pubkeyFor(`owner-${i}`);
    const mint = pubkeyFor(`mint-${i % 32}`);
    for (const tokenProgram of [S.SPL_TOKEN_PROGRAM_ID, S.SPL_TOKEN_2022_PROGRAM_ID]) {
      const ataSeeds = [owner, tokenProgram, mint].map((key) => S.decodePubkey(key));
      const { address } = uncachedPda(ataSeeds, S.ASSOCIATED_TOKEN_PROGRAM_ID);
      assert.equal(ataFor(owner, mint, tokenProgram), address);
      assert.equal(ataFor(owner, mint, tokenProgram), address);
    }
  }
});

test("warmed ATA and PDA lookups perform zero derivation hashes across 250 repetitions", (t) => {
  const owner = pubkeyFor("count-owner");
  const mint = pubkeyFor("count-mint");
  const programId = pubkeyFor("count-program");
  const otherProgram = pubkeyFor("count-other-program");
  const seeds = [Buffer.from("a"), Buffer.from("bc")];
  const hashes = t.mock.method(crypto, "createHash");
  const ata = ataFor(owner, mint);
  const pda = S.findProgramAddress(seeds, programId);
  const coldCount = hashes.mock.callCount();
  assert.ok(coldCount >= 2);
  for (let i = 0; i < 250; i += 1) {
    assert.equal(ataFor(owner, mint), ata);
    assert.deepEqual(S.findProgramAddress(seeds, programId), pda);
  }
  assert.equal(hashes.mock.callCount(), coldCount);

  // Solana hashes concatenated seed bytes. The cache still keys each seed separately.
  assert.deepEqual(S.findProgramAddress([Buffer.from("ab"), Buffer.from("c")], programId), pda);
  assert.ok(hashes.mock.callCount() > coldCount);
  const partitionCount = hashes.mock.callCount();
  assert.deepEqual(S.findProgramAddress(["a", "bc"], programId), pda);
  assert.equal(hashes.mock.callCount(), partitionCount, "equivalent seed bytes use the same entry");
  assert.notDeepEqual(S.findProgramAddress(seeds, otherProgram), pda, "the owning program is part of the key");
  assert.notEqual(ataFor(mint, owner), ata, "owner and mint inputs are ordered");
  seeds[0][0] = 0x7a;
  assert.notDeepEqual(S.findProgramAddress(seeds, programId), pda, "changed seed bytes miss");
});

test("each bounded address cache evicts least recently used entries", (t) => {
  const limit = 2_048;
  const owner = pubkeyFor("eviction-owner");
  const mints = Array.from({ length: limit + 1 }, (_, i) => pubkeyFor(`eviction-mint-${i}`));
  const programId = pubkeyFor("eviction-program");
  const hashes = t.mock.method(crypto, "createHash");
  for (const [derive, deriveInvalid] of [
    [(i) => ataFor(owner, mints[i]), () => ataFor(owner, "bad mint")],
    [(i) => S.findProgramAddress([`seed-${i}`], programId).address, () => S.findProgramAddress([Buffer.alloc(33)], programId)],
  ]) {
    const first = derive(0);
    const second = derive(1);
    for (let i = 2; i < limit; i += 1) derive(i);
    const warmCount = hashes.mock.callCount();
    assert.throws(deriveInvalid);
    assert.equal(derive(0), first, "refresh the oldest entry");
    assert.equal(hashes.mock.callCount(), warmCount, "invalid input did not evict a valid entry");
    derive(limit);
    const fullCount = hashes.mock.callCount();
    assert.equal(derive(0), first);
    assert.equal(hashes.mock.callCount(), fullCount);
    assert.equal(derive(1), second, "the evicted address is derived again");
    assert.ok(hashes.mock.callCount() > fullCount);
  }
});

test("invalid ATA keys and PDA seeds still refuse with warm caches", (t) => {
  const owner = pubkeyFor("invalid-owner-test");
  const mint = pubkeyFor("invalid-mint-test");
  const programId = pubkeyFor("invalid-program-test");
  const ata = ataFor(owner, mint);
  const pda = S.findProgramAddress([Buffer.of(1)], programId);
  const hashes = t.mock.method(crypto, "createHash");
  for (let i = 0; i < 2; i += 1) {
    assert.throws(() => ataFor(Object(owner), mint), { code: "INVALID_PUBKEY" });
    assert.throws(() => ataFor(owner, "0".repeat(32)), { code: "INVALID_BASE58" });
    assert.throws(() => ataFor(owner, mint, programId), { code: "INVALID_TOKEN_PROGRAM" });
    assert.throws(() => S.findProgramAddress([[257]], programId), { code: "INVALID_BYTES" });
    assert.throws(() => S.findProgramAddress([Buffer.alloc(33)], programId), { code: "INVALID_SEEDS" });
    assert.throws(() => S.findProgramAddress([Buffer.of(1)], Object(programId)), { code: "INVALID_PUBKEY" });
  }
  assert.equal(ataFor(owner, mint), ata);
  assert.deepEqual(S.findProgramAddress([Buffer.of(1)], programId), pda);
  assert.equal(hashes.mock.callCount(), 0);
});
