// Kit v2.6 (REPORT section 3, CEIL-8): Felix liquidation rewards land on the hot key; an owner-configured sweep moves
// them to the configured cold treasury. Disarmed by default, rate-limited, refuses an unset treasury or the hot key.
// Stub provider only: nothing leaves the process.
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import {
  createFelixKeeper, loadFelixConfig, sweepConfigProblem, pickRewardSweep, SWEEP_GAS_CAP,
} from "../../felix_cdp_keeper.mjs";

const E18 = 10n ** 18n;
const q = (n) => ethers.toQuantity(n);
const lc = (a) => String(a).toLowerCase();
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-v26s-${tag}-`));
const rand = () => ethers.Wallet.createRandom().address;
const ERC20 = new ethers.Interface(["function balanceOf(address) view returns (uint256)", "function transfer(address,uint256) returns (bool)"]);
const TREASURY = rand();
const TOK_A = rand();
const TOK_B = rand();

/** The broadcasting endpoint (`send` only, as ethers JsonRpcProvider). Balances by token; a broadcast mines at once. */
function stubChain({ balances = { [lc(TOK_A)]: 3n * E18, [lc(TOK_B)]: 1n * E18 }, onSend = null } = {}) {
  const st = { nonce: 7, balances, sent: [], now: () => Date.now() };
  st.provider = {
    send: async (m, p = []) => {
      switch (m) {
        case "eth_getBlockByNumber": return { number: "0x64", timestamp: q(Math.floor(st.now() / 1000)), baseFeePerGas: q(10n ** 8n), gasLimit: "0x2dc6c0" };
        case "eth_getTransactionCount": return q(st.nonce);
        case "eth_getBalance": return q(10n * E18);
        case "eth_usingBigBlocks": return false;
        case "eth_call": return ERC20.encodeFunctionResult("balanceOf", [st.balances[lc(p[0].to)] ?? 0n]);
        case "eth_estimateGas": return q(52_000);
        case "eth_sendRawTransaction": {
          const tx = ethers.Transaction.from(p[0]);
          if (onSend) onSend(tx);
          st.sent.push(tx);
          st.nonce += 1;
          st.balances[lc(tx.to)] = 0n;
          return tx.hash;
        }
        case "eth_getTransactionByHash": return null;
        case "eth_getTransactionReceipt": {
          const tx = st.sent.find((t) => lc(t.hash) === lc(p[0]));
          return tx ? { transactionHash: tx.hash, blockNumber: "0x65", status: "0x1", gasUsed: q(51_000), effectiveGasPrice: q(2n * 10n ** 8n) } : null;
        }
        default: throw new Error(`unexpected ${m}`);
      }
    },
  };
  return st;
}

function sweeper({ env = {}, chain = stubChain(), dir = tmp("k"), now = () => Date.now() } = {}) {
  const wallet = ethers.Wallet.createRandom();
  const signer = { getAddress: async () => wallet.address, signTransaction: (tx) => wallet.signTransaction(tx) };
  const config = loadFelixConfig({
    APEX_FELIX_SWEEP_ARMED: "1", APEX_FELIX_SWEEP_TREASURY_ADDRESS: TREASURY, APEX_FELIX_SWEEP_MIN_USD: "50", ...env,
  });
  chain.now = now;
  const k = createFelixKeeper({ rpc: { call: async () => { throw new Error("scan rpc unused"); }, batch: async () => [] }, config, signer, provider: chain.provider, stateDir: dir, now, log: () => {}, sleepFn: async () => {}, receiptPollMs: 1 });
  k.state.armed = true;
  k.state.from = wallet.address;
  Object.assign(k.state.branches[0], { ok: true, payoutToken: TOK_A, payoutDecimals: 18, priceE18: 40n * E18 });   // $120
  Object.assign(k.state.branches[1], { ok: true, payoutToken: TOK_B, payoutDecimals: 18, priceE18: 90_000n * E18 }); // $90,000
  return { k, chain, dir, wallet, config };
}

describe("Felix reward sweep (kit v2.6)", () => {
  test("ships disarmed with no treasury and no threshold; every unsafe treasury is refused", () => {
    const c = loadFelixConfig({});
    assert.equal(c.sweepArmed, false);
    assert.equal(c.sweepTreasury, "");
    assert.equal(c.sweepMinUsd, null, "no default threshold: the owner's number");
    assert.equal(c.sweepMinIntervalS, 3600);
    const hot = rand();
    const armed = (o) => ({ sweepArmed: true, sweepTreasury: TREASURY, sweepMinUsd: 50, ...o });
    assert.equal(sweepConfigProblem(c, hot), "SWEEP_DISARMED");
    assert.equal(sweepConfigProblem(armed({ sweepTreasury: "" }), hot), "SWEEP_TREASURY_UNSET");
    assert.equal(sweepConfigProblem(armed({ sweepTreasury: ethers.ZeroAddress }), hot), "SWEEP_TREASURY_ZERO");
    assert.equal(sweepConfigProblem(armed({ sweepTreasury: hot.toLowerCase() }), hot), "SWEEP_TREASURY_IS_HOT_KEY");
    assert.equal(sweepConfigProblem(armed({}), null), "SWEEP_TREASURY_IS_HOT_KEY", "no known hot key: refused");
    assert.equal(sweepConfigProblem(armed({ sweepTreasury: TOK_A }), hot, [TOK_A]), "SWEEP_TREASURY_IS_TOKEN");
    assert.equal(sweepConfigProblem(armed({ sweepMinUsd: null }), hot), "SWEEP_MIN_USD_UNSET");
    assert.equal(sweepConfigProblem(armed({}), hot, [TOK_A]), null);
    assert.throws(() => loadFelixConfig({ APEX_FELIX_SWEEP_TREASURY_ADDRESS: "not-an-address" }), /not an address/);
    assert.throws(() => loadFelixConfig({ APEX_FELIX_SWEEP_MIN_INTERVAL_S: "10" }), /APEX_FELIX_SWEEP_MIN_INTERVAL_S/);
  });

  test("pickRewardSweep takes the most valuable balance at or above the threshold (exact BigInt)", () => {
    const rows = [
      { token: TOK_A, decimals: 18, raw: 3n * E18, priceE18: 40n * E18 },
      { token: TOK_B, decimals: 8, raw: 100_000n, priceE18: 90_000n * E18 },          // 0.001 x $90k = $90
      { token: rand(), decimals: 18, raw: null, priceE18: E18 },
      { token: rand(), decimals: 18, raw: 10n ** 30n, priceE18: null },
    ];
    assert.equal(pickRewardSweep(rows, 50n * E18).token, TOK_A);
    assert.equal(pickRewardSweep(rows, 50n * E18).usdE18, 120n * E18);
    assert.equal(pickRewardSweep(rows, 121n * E18), null);
    assert.equal(pickRewardSweep(rows, null), null);
  });

  test("disarmed (the default) the keeper never sweeps", async () => {
    const { k, chain } = sweeper({ env: { APEX_FELIX_SWEEP_ARMED: "0" } });
    assert.equal(await k.maybeSweep(40), null);
    assert.equal(chain.sent.length, 0);
  });

  test("armed: one transfer of the whole most-valuable balance to the configured treasury, recorded before the broadcast", async () => {
    let recordAtSend = null;
    const dir = tmp("send");
    const chain = stubChain({ onSend: () => { recordAtSend = JSON.parse(fs.readFileSync(path.join(dir, "felix_pending_tx.json"), "utf-8")); } });
    const { k } = sweeper({ chain, dir });
    const r = await k.maybeSweep(40);
    assert.equal(r.status, "SWEEP_CONFIRMED", JSON.stringify(r));
    assert.equal(chain.sent.length, 1);
    const tx = chain.sent[0];
    assert.equal(lc(tx.to), lc(TOK_B), "the $90,000 balance first");
    const [to, amount] = ERC20.decodeFunctionData("transfer", tx.data);
    assert.equal(lc(to), lc(TREASURY));
    assert.equal(amount, 1n * E18, "the whole balance");
    assert.equal(tx.value, 0n, "native HYPE is never swept");
    assert.equal(tx.nonce, 7);
    assert.ok(tx.gasLimit <= SWEEP_GAS_CAP);
    assert.equal(recordAtSend.kind, "REWARD_SWEEP");
    assert.equal(lc(recordAtSend.hash), lc(tx.hash));
    assert.equal(fs.existsSync(path.join(dir, "felix_pending_tx.json")), false, "cleared once the gas is charged");
    assert.ok(k.state.breaker.chargedTx.includes(lc(tx.hash)), "the sweep's gas is on the breaker");
  });

  test("rate-limited: the slot is spent before signing, a restart inside the interval does not sweep again", async () => {
    const t = { v: Date.parse("2026-12-06T00:00:00Z") };
    const dir = tmp("rate");
    const chain = stubChain();
    const a = sweeper({ chain, dir, now: () => t.v });
    assert.equal((await a.k.maybeSweep(40)).status, "SWEEP_CONFIRMED");
    const b = sweeper({ chain, dir, now: () => t.v + 60_000 });             // restarted a minute later
    const r = await b.k.maybeSweep(40);
    assert.equal(r.status, "SWEEP_RATE_LIMITED");
    assert.equal(r.nextAtUtc, "2026-12-06T01:00:00.000Z");
    const c = sweeper({ chain, dir, now: () => t.v + 3_600_000 });
    assert.equal((await c.k.maybeSweep(40)).status, "SWEEP_CONFIRMED", "the next balance after the interval");
    assert.equal(lc(chain.sent[1].to), lc(TOK_A));
    assert.equal(chain.sent.length, 2);
  });

  test("below the threshold, halted, or with a pending record: nothing is sent and the rate slot is kept", async () => {
    const low = sweeper({ env: { APEX_FELIX_SWEEP_MIN_USD: "1000000" } });
    assert.equal((await low.k.maybeSweep(40)).status, "SWEEP_BELOW_THRESHOLD");
    assert.equal(fs.existsSync(path.join(low.dir, "felix_sweep_state.json")), false);
    const halted = sweeper();
    fs.writeFileSync(path.join(halted.dir, "felix_HALT"), "owner stop");
    assert.equal((await halted.k.maybeSweep(40)).status, "SWEEP_BREAKER_BLOCKED");
    const pend = sweeper();
    fs.writeFileSync(path.join(pend.dir, "felix_pending_tx.json"), "{}");
    assert.equal((await pend.k.maybeSweep(40)).status, "SKIP_PENDING_TX_UNRECONCILED");
    for (const s of [low, halted, pend]) assert.equal(s.chain.sent.length, 0);
  });

  test("a treasury equal to the hot key: refused at send time, and an armed keeper refuses to start", async () => {
    const s = sweeper();
    s.config.sweepTreasury = s.wallet.address;
    assert.equal((await s.k.maybeSweep(40)).status, "SWEEP_REFUSED_SWEEP_TREASURY_IS_HOT_KEY");
    assert.equal(s.chain.sent.length, 0);
    const wallet = ethers.Wallet.createRandom();
    const chain = stubChain();
    const mk = (env) => createFelixKeeper({
      rpc: { call: async () => { throw new Error("unused"); }, batch: async () => [] },
      config: loadFelixConfig({ APEX_FELIX_LIVE_ARMED: "1", APEX_FELIX_SWEEP_ARMED: "1", APEX_FELIX_SWEEP_MIN_USD: "50", ...env }),
      signer: { getAddress: async () => wallet.address, signTransaction: (tx) => wallet.signTransaction(tx) }, provider: chain.provider, stateDir: tmp("init"), log: () => {},
    });
    await assert.rejects(mk({ APEX_FELIX_SWEEP_TREASURY_ADDRESS: wallet.address }).init(), /refusing to arm the reward sweep: SWEEP_TREASURY_IS_HOT_KEY/);
    await assert.rejects(mk({}).init(), /SWEEP_TREASURY_UNSET/);
    await assert.rejects(mk({ APEX_FELIX_SWEEP_TREASURY_ADDRESS: TREASURY, APEX_FELIX_SWEEP_MIN_USD: "" }).init(), /SWEEP_MIN_USD_UNSET/);
    const ok = await mk({ APEX_FELIX_SWEEP_TREASURY_ADDRESS: TREASURY }).init();
    assert.equal(ok.sweep.armed, true);
    assert.equal(lc(ok.sweep.treasury), lc(TREASURY));
  });
});
