// W69 follow-up (Gemini, #791): Sky's Dog / Clipper exist on Ethereum mainnet only. Dog.bark
// (KEEPER_SKY_DOG_ADDRESS), legacy Clipper.redo rows (KEEPER_SKY_AUCTIONS_JSON) and Clipper.take rows
// (KEEPER_SKY_TAKES_JSON) must grant chain 1 call-policy rules only, never one per configured chain.
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const DOG = A(0xd06);
const CLIP_REDO = A(0xc1a);
const CLIP_TAKE = A(0xc1b);
const SEL = Object.freeze({ bark: "0xed998908", redo: "0xd843416d", take: "0x81a794cb" });
const policyOf = (env, chains) => S.buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map(chains.map((c) => [c, { chainId: c }])) }, env });
const env = {
  KEEPER_ENABLE_PEGKEEPER: "0",
  KEEPER_SKY_DOG_ADDRESS: DOG,
  KEEPER_SKY_AUCTIONS_JSON: JSON.stringify([{ clipper: CLIP_REDO }]),
  KEEPER_SKY_TAKES_JSON: JSON.stringify([{ clipper: CLIP_TAKE }]),
};
const skyKeys = (policy) => [...policy.rules.keys()].filter((k) => [DOG, CLIP_REDO, CLIP_TAKE].some((a) => k.includes(`|${a}|`))).sort();

test("selectors used here are the real ones (pinned against the signer's own table)", () => {
  assert.equal(S.POLICY_SELECTORS.dogBark, SEL.bark);
  assert.equal(S.POLICY_SELECTORS.clipperRedo, SEL.redo);
  assert.equal(S.POLICY_SELECTORS.clipperTake, SEL.take);
});

test("buildEvmCallPolicy keeps no one-rule-per-configured-chain helper (`everywhere` had no caller left after #795)", () => {
  const src = fs.readFileSync(new URL("../../evm_live_signer.mjs", import.meta.url), "utf8");
  assert.doesNotMatch(src, /\b(?:const|let|var|function)\s+everywhere\b/);
});

test("Dog.bark, legacy redo and take rows grant chain 1 rules only on a multi-chain session", () => {
  const keys = skyKeys(policyOf(env, [1, 8453, 42161]));
  assert.ok(keys.length >= 3, `expected the three chain-1 Sky rules, got ${JSON.stringify(keys)}`);
  for (const k of keys) assert.ok(k.startsWith("1|"), `Sky rule on a non-mainnet chain: ${k}`);
  assert.ok(keys.some((k) => k.startsWith(`1|${DOG}|`)));
  assert.ok(keys.some((k) => k.startsWith(`1|${CLIP_REDO}|`)));
  assert.ok(keys.some((k) => k.startsWith(`1|${CLIP_TAKE}|`)));
});

test("a session without chain 1 gets no Sky rules at all", () => {
  assert.deepEqual(skyKeys(policyOf(env, [8453, 42161])), []);
});

test("callPolicyProblem refuses Dog.bark on chain 8453 and allows it on chain 1", () => {
  const policy = policyOf(env, [1, 8453]);
  const data = `${SEL.bark}${"0".repeat(64 * 3)}`;
  assert.equal(S.callPolicyProblem(policy, { chainId: 1, to: DOG, data, value: 0n }) ?? null, null);
  assert.ok(S.callPolicyProblem(policy, { chainId: 8453, to: DOG, data, value: 0n }));
});
