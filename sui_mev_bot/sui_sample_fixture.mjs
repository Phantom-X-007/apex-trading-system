/**
 * Offline `--sample` fixture for `sui_keeper.mjs` (disarmed only; zero network I/O).
 *
 * The chain data is the keeper unit-test fixture (`test/unit/sui_ptb.test.mjs`, `keeperFixture` + `plan()`): checkpoint
 * 42 ten ms before a fixed clock, reference gas price 750, a 1 SUI operator balance, two 2 SUI gas coins, gas used
 * 100 + 20 - 40 MIST, and the DeepBook flash-loan LST route. Four candidates walk the real scan -> simulate -> gate ->
 * plan path: one plans, and three are refused by real gates (stale checkpoint, net profit below minimum after gas, a
 * simulated Move abort). The transport answers only from these constants; it has no fetch, socket or URL.
 */
import { buildDeepBookLstArbPtb, encodePtb } from './ptb_builder.mjs';

export const SAMPLE_NOW_MS = 1_795_737_600_000;
export const SAMPLE_OPERATOR = `0x${'a'.repeat(64)}`;
export const SAMPLE_TREASURY = `0x${'b'.repeat(64)}`;
const SUI = '0x2::sui::SUI';
const LST = '0x9::lst::LST';
const CHAIN = '35834a8a';
const GAS = Object.freeze({ computationCost: '100', storageCost: '20', storageRebate: '40' });
const flash = {
  packageId: '0x5', pool: { objectId: '0x12', initialSharedVersion: '2', mutable: true },
  baseType: SUI, quoteType: '0x8::usdc::USDC', side: 'base', amount: '10000',
};
const stage = (name, inputType, outputType) => ({ inputType, outputType, calls: [{ target: `0x14::protocol::${name}`, args: ['$coin'] }] });
const plan = (minProfitUnits) => ({
  flash, minProfitUnits, protocol: 'spring_sui', dex: 'cetus', direction: 'discount',
  conversion: stage('unstake', LST, SUI), swap: stage('swap', SUI, LST),
});

// id, PTB profit floor, candidate checkpoint, simulated coin value (null = Move abort), expected keeper outcome.
const ROWS = Object.freeze([
  ['sample_lst_discount_profitable', '200', '42', 500n, 'PLANNED'],
  ['sample_lst_discount_stale_checkpoint', '200', '38', 500n, 'STALE_CANDIDATE'],
  ['sample_lst_discount_thin_edge', '10', '42', 50n, 'NET_PROFIT_BELOW_MINIMUM'],
  ['sample_lst_discount_move_abort', '300', '42', null, 'SIMULATION_REVERTED'],
]);
export const SAMPLE_EXPECTED_OUTCOMES = Object.freeze(Object.fromEntries(ROWS.map((r) => [r[0], r[4]])));

function inspection(value, profitResult) {
  if (value === null) {
    return { effects: { status: { status: 'failure', error: 'MoveAbort(sample, 1)' }, gasUsed: GAS }, results: [] };
  }
  const bytes = Buffer.alloc(8);
  bytes.writeBigUInt64LE(value);
  const results = [];
  results[profitResult] = { returnValues: [[Array.from(bytes), 'u64']] };
  return { effects: { status: { status: 'success' }, gasUsed: GAS }, results };
}

/** Builds the offline transport + candidate feed. `calls` counts every transport method the keeper used. */
export function createSuiSampleFixture({ treasury = SAMPLE_TREASURY } = {}) {
  const calls = {};
  const bySimBytes = new Map();
  const candidates = ROWS.map(([id, minProfitUnits, checkpoint, value]) => {
    const ptb = buildDeepBookLstArbPtb({ ...plan(minProfitUnits), treasury });
    bySimBytes.set(encodePtb(ptb), inspection(value, ptb.profitResult));
    return { id, kind: 'lst', plan: plan(minProfitUnits), checkpoint, oracleMs: SAMPLE_NOW_MS - 50, valuation: { numerator: '1', denominator: '1' } };
  });
  const method = (name, fn) => async (...args) => { calls[name] = (calls[name] ?? 0) + 1; return fn(...args); };
  const rpc = Object.freeze({
    transportKind: 'offline_sample_fixture',
    sui_getChainIdentifier: method('sui_getChainIdentifier', () => CHAIN),
    sui_getLatestCheckpointSequenceNumber: method('sui_getLatestCheckpointSequenceNumber', () => '42'),
    sui_getCheckpoint: method('sui_getCheckpoint', () => ({ sequenceNumber: '42', timestampMs: String(SAMPLE_NOW_MS - 10) })),
    sui_getReferenceGasPrice: method('sui_getReferenceGasPrice', () => '750'),
    suix_getBalance: method('suix_getBalance', () => ({ totalBalance: '1000000000', coinType: SUI })),
    suix_getCoins: method('suix_getCoins', () => ({
      data: [
        { coinObjectId: `0x${'c1'.repeat(32)}`, version: '101', digest: 'CoinDigest101', balance: '2000000000' },
        { coinObjectId: `0x${'c2'.repeat(32)}`, version: '202', digest: 'CoinDigest202', balance: '2000000000' },
      ],
      nextCursor: null,
      hasNextPage: false,
    })),
    sui_devInspectTransactionBlock: method('sui_devInspectTransactionBlock', (_sender, bytes) => {
      const result = bySimBytes.get(bytes);
      if (!result) throw new Error('sample fixture has no simulation for these bytes');
      return structuredClone(result);
    }),
  });
  return Object.freeze({
    rpc,
    calls,
    candidates: async () => structuredClone(candidates),
    now: () => SAMPLE_NOW_MS,
    env: Object.freeze({
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_OPERATOR: SAMPLE_OPERATOR,
      SUI_MEV_TREASURY: treasury,
      SUI_MEV_CANDIDATES_FILE: '',
      SUI_MEV_REGISTRY_FILE: '',
    }),
  });
}
