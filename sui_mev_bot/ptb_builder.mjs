import { redactUrl } from './sui_rpc.mjs';
import { formatTypeTag } from './sui_bcs_ptb.mjs';

const BPS = 10_000n;
const U64_MAX = (1n << 64n) - 1n;
const COMMAND_LIMIT = 1024;
const BASE58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
const SUI_TYPE = '0x2::sui::SUI';
// LST issuers: haSUI (haedal), afSUI (aftermath), vSUI (volo), sSUI (spring_sui), stSUI (alphafi).
const LSTS = ['spring_sui', 'haedal', 'alphafi', 'volo', 'aftermath'];
const DEXES = ['cetus', 'deepbook_v3', 'turbos', 'aftermath', 'bluefin', 'momentum'];
const LENDERS = ['current', 'suilend', 'navi', 'scallop', 'fluid_sui', 'bucket_v2'];
const FLASH_CALL = /^(borrow|return)_flashloan_(base|quote)$/;
// Move framework packages (0x1 std, 0x2 sui, 0x3 sui_system): never a flash-loan lender.
const FRAMEWORK_PACKAGES = new Set(['0x1', '0x2', '0x3'].map((id) => '0x' + id.slice(2).padStart(64, '0')));

function requireValue(condition, message) {
  if (!condition) throw new Error(redactUrl(message));
}

export function exactUint(value, label, minimum = 0n, maximum = U64_MAX) {
  requireValue(typeof value === 'bigint' || (typeof value === 'string' && /^[0-9]{1,40}$/.test(value)),
    'Invalid ' + label);
  const amount = BigInt(value);
  requireValue(amount >= minimum && amount <= maximum, 'Invalid ' + label);
  return amount;
}

export function epochMs(value) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
    ? value : Number(exactUint(value, 'timestamp', 1n, BigInt(Number.MAX_SAFE_INTEGER)));
}

export function normalizeAddress(value) {
  requireValue(typeof value === 'string' && /^0x[a-f0-9]{1,64}$/i.test(value), 'Invalid Sui address');
  return '0x' + value.slice(2).toLowerCase().padStart(64, '0');
}

function idBytes(value) { return Buffer.from(normalizeAddress(value).slice(2), 'hex'); }

function abi(target) {
  requireValue(typeof target === 'string' && /^0x[a-f0-9]{1,64}::[a-z_]\w*::[a-z_]\w*$/i.test(target),
    'Invalid Move call target');
  const [pkg, mod, fun] = target.split('::');
  return [normalizeAddress(pkg), mod, fun];
}

function uleb(value) {
  const bytes = [];
  do {
    const part = value % 128;
    value = Math.floor(value / 128);
    bytes.push(part + (value > 0 ? 128 : 0));
  } while (value > 0);
  return Buffer.from(bytes);
}

function little64(value) {
  const bytes = Buffer.alloc(8);
  bytes.writeBigUInt64LE(exactUint(value, 'u64'));
  return bytes;
}

function little16(value) {
  requireValue(Number.isInteger(value) && value >= 0 && value <= 65535, 'Invalid PTB index');
  const bytes = Buffer.alloc(2);
  bytes.writeUInt16LE(value);
  return bytes;
}

function vector(list) { return Buffer.concat([uleb(list.length), ...list]); }
function sized(bytes) { return Buffer.concat([uleb(bytes.length), bytes]); }
function textBytes(text) { return sized(Buffer.from(text)); }

function typeTag(value) {
  requireValue(typeof value === 'string' && value.length <= 2048, 'Invalid Move type');
  const token = /\s*(0x[a-f0-9]+|[a-z_]\w*|::|[<>,])/iy;
  const source = value.trim();
  let position = 0;
  let next;

  function read() {
    token.lastIndex = position;
    next = token.exec(source)?.[1];
    if (next !== undefined) position = token.lastIndex;
  }

  function take(wanted) {
    requireValue(next !== undefined && (wanted === undefined || next === wanted), 'Invalid Move type');
    const current = next;
    read();
    return current;
  }

  function parse(depth) {
    requireValue(depth <= 16, 'Move type nesting too deep');
    const head = take();
    const primitive = ['bool', 'u8', 'u64', 'u128', 'address', 'signer', '', '', 'u16', 'u32', 'u256']
      .indexOf(head);
    if (primitive >= 0) return uleb(primitive);
    if (head === 'vector') {
      take('<');
      const child = parse(depth + 1);
      take('>');
      return Buffer.concat([uleb(6), child]);
    }
    const address = idBytes(head);
    take('::');
    const mod = take();
    take('::');
    const name = take();
    requireValue(/^[a-z_]\w*$/i.test(mod) && /^[a-z_]\w*$/i.test(name), 'Invalid Move type identifier');
    const params = [];
    if (next === '<') {
      take('<');
      do {
        if (params.length) take(',');
        params.push(parse(depth + 1));
      } while (next === ',');
      take('>');
    }
    return Buffer.concat([uleb(7), address, textBytes(mod), textBytes(name), vector(params)]);
  }

  read();
  const output = parse(0);
  requireValue(position === source.length && next === undefined, 'Invalid Move type suffix');
  return output;
}

function sameType(left, right) { return typeTag(left).equals(typeTag(right)); }

function digestBytes(value) {
  requireValue(typeof value === 'string' && /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(value), 'Invalid object digest');
  let number = 0n;
  for (const digit of value) number = number * 58n + BigInt(BASE58.indexOf(digit));
  const zeros = /^1*/.exec(value)[0].length;
  let hex = number === 0n ? '' : number.toString(16);
  if (hex.length % 2) hex = '0' + hex;
  const bytes = Buffer.concat([Buffer.alloc(zeros), Buffer.from(hex, 'hex')]);
  requireValue(bytes.length === 32, 'Invalid object digest length');
  return bytes;
}

function inputBytes(input) {
  if (input?.kind === 'shared') {
    requireValue(typeof input.mutable === 'boolean', 'Missing shared object mutability');
    return Buffer.concat([uleb(1), uleb(1), idBytes(input.objectId),
      little64(exactUint(input.initialSharedVersion, 'shared object version', 1n)), uleb(Number(input.mutable))]);
  }
  if (input?.kind === 'owned') {
    return Buffer.concat([uleb(1), uleb(0), idBytes(input.objectId),
      little64(exactUint(input.version, 'owned object version', 1n)), sized(digestBytes(input.digest))]);
  }
  requireValue(input?.kind === 'pure', 'Invalid PTB input');
  const { type, value } = input;
  if (type === 'u64') return Buffer.concat([uleb(0), sized(little64(value))]);
  if (type === 'address') return Buffer.concat([uleb(0), sized(idBytes(value))]);
  if (type === 'bool' && typeof value === 'boolean') return Buffer.from([0, 1, Number(value)]);
  requireValue(type === 'bcs' && typeof value === 'string' && /^(?:[a-f0-9]{2}){1,8192}$/i.test(value),
    'Invalid pure PTB input');
  return Buffer.concat([uleb(0), sized(Buffer.from(value, 'hex'))]);
}

function argBytes(arg, at, inputCount) {
  requireValue(arg && typeof arg === 'object', 'Invalid PTB argument');
  if (Object.hasOwn(arg, 'input')) {
    requireValue(Object.keys(arg).length === 1 && arg.input < inputCount, 'Invalid PTB input reference');
    return Buffer.concat([uleb(1), little16(arg.input)]);
  }
  requireValue(Object.hasOwn(arg, 'result') && arg.result < at, 'Invalid PTB result reference');
  const nested = Object.hasOwn(arg, 'index');
  requireValue(Object.keys(arg).length === (nested ? 2 : 1), 'Invalid PTB result reference');
  return nested ? Buffer.concat([uleb(3), little16(arg.result), little16(arg.index)])
    : Buffer.concat([uleb(2), little16(arg.result)]);
}

function commandArgs(command) {
  switch (command?.kind) {
    case 'MoveCall':
      requireValue(Array.isArray(command.args) && Array.isArray(command.typeArgs), 'Invalid Move call');
      return command.args;
    case 'TransferObjects':
      requireValue(Array.isArray(command.objects) && command.objects.length, 'Missing transfer objects');
      return [...command.objects, command.address];
    case 'SplitCoins':
      requireValue(Array.isArray(command.amounts) && command.amounts.length, 'Missing split amounts');
      return [command.coin, ...command.amounts];
    case 'MergeCoins':
      requireValue(Array.isArray(command.sources) && command.sources.length, 'Missing merge sources');
      return [command.destination, ...command.sources];
    default:
      requireValue(false, 'Unsupported PTB command');
  }
}

export function validateHotPotatoBalance(ptb) {
  requireValue(Array.isArray(ptb?.commands) && ptb.commands.length >= 1 &&
    ptb.commands.length <= COMMAND_LIMIT, 'PTB must contain 1 to 1,024 commands');
  requireValue(Array.isArray(ptb.inputs) && ptb.inputs.length <= 65535, 'Invalid PTB inputs');
  const inputs = Array.from(ptb.inputs, inputBytes);
  const loans = new Map();
  for (const [at, command] of ptb.commands.entries()) {
    const args = commandArgs(command);
    const [pkg, mod, fun] = command.kind === 'MoveCall' ? abi(command.target) : [];
    const flash = fun?.match(FLASH_CALL);
    const returning = flash?.[1] === 'return';
    for (const [position, arg] of args.entries()) {
      argBytes(arg, at, inputs.length);
      if (loans.has(arg.result) && arg.index !== 0) {
        requireValue(arg.index === 1 && returning && position === 2, 'Invalid flash-loan receipt reference');
      }
    }
    if (!flash) continue;
    const pool = ptb.inputs[args[0]?.input];
    requireValue(mod === 'pool' && pool?.kind === 'shared' && pool.mutable && command.typeArgs.length === 2 &&
      args.length === (returning ? 3 : 2), 'Invalid flash-loan receipt ABI');
    const signature = [pkg, flash[2], inputs[args[0].input].toString('hex'),
      ...command.typeArgs.map((type) => typeTag(type).toString('hex'))].join('/');
    if (!returning) {
      const amount = ptb.inputs[args[1]?.input];
      requireValue(amount?.kind === 'pure' && amount.type === 'u64', 'Invalid flash borrow amount');
      loans.set(at, { signature, amount: exactUint(amount.value, 'borrow amount', 1n), returned: false });
      continue;
    }
    const loan = loans.get(args[2].result);
    requireValue(loan && !loan.returned && args[2].index === 1 && loan.signature === signature,
      'Missing, duplicate or mismatched flash-loan receipt');
    const split = ptb.commands[args[1].result];
    const repay = ptb.inputs[split?.amounts?.[0]?.input];
    requireValue(split?.kind === 'SplitCoins' && args[1].index === 0 && split.amounts.length === 1 &&
      repay?.kind === 'pure' && repay.type === 'u64' && exactUint(repay.value, 'repayment amount') === loan.amount,
    'Invalid flash-loan repayment split');
    loan.returned = true;
  }
  requireValue([...loans.values()].every((loan) => loan.returned), 'Unreturned flash-loan receipt');
  return true;
}

// Encodes the JSON-RPC dev-inspect TransactionKind, which omits sender, gas data and signatures.
export function encodePtb(ptb) {
  validateHotPotatoBalance(ptb);
  const commands = ptb.commands.map((command, at) => {
    const args = commandArgs(command).map((arg) => argBytes(arg, at, ptb.inputs.length));
    switch (command.kind) {
      case 'MoveCall': {
        const [pkg, mod, fun] = abi(command.target);
        return Buffer.concat([uleb(0), idBytes(pkg), textBytes(mod), textBytes(fun),
          vector(command.typeArgs.map(typeTag)), vector(args)]);
      }
      case 'TransferObjects': return Buffer.concat([uleb(1), vector(args.slice(0, -1)), args.at(-1)]);
      case 'SplitCoins': return Buffer.concat([uleb(2), args[0], vector(args.slice(1))]);
      case 'MergeCoins': return Buffer.concat([uleb(3), args[0], vector(args.slice(1))]);
    }
  });
  return Buffer.concat([uleb(0), vector(ptb.inputs.map(inputBytes)), vector(commands)]).toString('base64');
}

function stageCoin(stage, { coin, type }, call, input) {
  requireValue(stage && sameType(type, stage.inputType) && Array.isArray(stage.calls) && stage.calls.length,
    'Invalid route asset or missing Move calls');
  typeTag(stage.outputType);
  const results = [];
  let usedCoin = false;
  function localResult(reference) {
    const result = results[reference.call];
    requireValue(Number.isInteger(reference.call) && result !== undefined, 'Invalid route call result');
    if (reference.index === undefined) return { result };
    little16(reference.index);
    return { result, index: reference.index };
  }
  for (const step of stage.calls) {
    requireValue(Array.isArray(step?.args), 'Missing route call arguments');
    const args = step.args.map((arg) => {
      if (arg === '$coin') { usedCoin = true; return coin; }
      requireValue(arg && typeof arg === 'object', 'Invalid route argument');
      return Object.hasOwn(arg, 'call') ? localResult(arg) : input(arg);
    });
    requireValue(!abi(step.target)[2].match(FLASH_CALL), 'Flash-loan receipt calls belong to the composer');
    results.push(call(step.target, step.typeArgs ?? [], args));
  }
  requireValue(usedCoin, 'Route did not use its input coin');
  return { coin: localResult(stage.output ?? { call: results.length - 1 }), type: stage.outputType };
}

function buildFlashPtb({ flash, treasury, minProfitUnits }, legs) {
  requireValue(flash && ['base', 'quote'].includes(flash.side), 'Invalid flash-loan side');
  requireValue(!sameType(flash.baseType, flash.quoteType), 'Duplicate flash pool asset types');
  const typeArgs = [flash.baseType, flash.quoteType];
  const assetType = flash.side === 'base' ? flash.baseType : flash.quoteType;
  treasury = normalizeAddress(treasury);
  requireValue(BigInt(treasury) > 0n, 'Invalid treasury address');
  const minimum = exactUint(minProfitUnits, 'minimum profit', 1n);
  const amount = exactUint(flash.amount, 'borrow amount', 1n);
  requireValue(amount + minimum <= U64_MAX, 'Repayment and minimum profit exceed u64');
  const ptb = { inputs: [], commands: [], assetType, treasury, minProfitUnits: minimum };
  const objects = new Map();

  function input(arg) {
    const clean = structuredClone(arg);
    const bytes = inputBytes(clean);
    if (clean.kind !== 'pure') {
      const id = normalizeAddress(clean.objectId);
      const existing = objects.get(id);
      if (existing) {
        if (!bytes.equals(existing.bytes)) {
          // W68: one shared object taken read-only by a stage and mutably by a lender this PTB borrows from (or the
          // reverse) is one mutable CallArg, exactly as buildOptimizedFlashloanPtb merges it. Anything else conflicts.
          const prior = ptb.inputs[existing.reference.input];
          requireValue(clean.kind === 'shared' && prior.kind === 'shared' &&
            exactUint(clean.initialSharedVersion, 'shared object version', 1n) ===
            exactUint(prior.initialSharedVersion, 'shared object version', 1n), 'Conflicting PTB object inputs');
          prior.mutable = true;
          existing.bytes = inputBytes(prior);
        }
        return existing.reference;
      }
      objects.set(id, { bytes, reference: { input: ptb.inputs.length } });
    }
    const index = ptb.inputs.push(clean) - 1;
    return { input: index };
  }

  function add(command) {
    requireValue(ptb.commands.length < COMMAND_LIMIT, 'PTB must contain 1 to 1,024 commands');
    return ptb.commands.push(command) - 1;
  }

  const call = (target, typeArgs, args) => add({ kind: 'MoveCall', target, typeArgs: [...typeArgs], args });
  const pure = (type, value) => input({ kind: 'pure', type, value });
  const split = (coin, amountArg) => ({ result: add({ kind: 'SplitCoins', coin, amounts: [amountArg] }), index: 0 });
  // W68 water-fill: up to 8 loans in this one PTB (`flash.loans`; absent = the single DeepBook loan of `flash`). A
  // DeepBook V3 loan uses pool::borrow_flashloan_<side> / return_flashloan_<side> (fee 0); a `call` loan uses the
  // registry's allowlisted borrow(..$amount) -> (Coin<T>, Receipt) and repay(..$repayCoin, $receipt). Each loan repays
  // exactly principal + fee, and its receipt is consumed once, by its own repay call (audited below).
  const loans = flash.loans === undefined ? [{ ...flash, kind: 'deepbook_v3' }] : flash.loans;
  requireValue(Array.isArray(loans) && loans.length >= 1 && loans.length <= MAX_LOANS, 'Invalid flash-loan list');
  const reserved = new Set();
  // Lender / pool objects of this PTB's loans that a stage may not take as an input (the route's own flash pool keeps
  // its pre-W68 behaviour: a stage may trade on it).
  const ownPool = flash.pool?.objectId ? normalizeAddress(flash.pool.objectId) : null;
  const loanObjects = new Set();
  let total = 0n;
  let owed = 0n;
  const taken = loans.map((loan) => {
    const principal = exactUint(loan?.amount, 'borrow amount', 1n);
    const fee = exactUint(loan.fee ?? '0', 'flash-loan fee');
    total += principal;
    owed += principal + fee;
    if (loan.kind === 'deepbook_v3') {
      requireValue(['base', 'quote'].includes(loan.side) && !sameType(loan.baseType, loan.quoteType) && fee === 0n &&
        sameType(loan.side === 'base' ? loan.baseType : loan.quoteType, assetType), 'Invalid DeepBook flash loan');
      const target = normalizeAddress(loan.packageId) + '::pool::';
      const types = [loan.baseType, loan.quoteType];
      const pool = input({ ...loan.pool, kind: 'shared' });
      if (normalizeAddress(loan.pool.objectId) !== ownPool) loanObjects.add(normalizeAddress(loan.pool.objectId));
      const owedArg = pure('u64', principal); // one input for borrow and repay, as before multi-loan support
      const at = call(target + 'borrow_flashloan_' + loan.side, types, [pool, owedArg]);
      return { at, owedArg, repay: (part) => call(target + 'return_flashloan_' + loan.side, types, [pool, part, { result: at, index: 1 }]) };
    }
    requireValue(loan.kind === 'call' && sameType(loan.coinType, assetType) && loan.lender?.kind === 'shared' &&
      loan.lender.mutable === true && loan.borrow && loan.repay, 'Invalid flash loan');
    const [borrowTarget, repayTarget] = [loan.borrow, loan.repay].map((step) => {
      const [pkg, , fun] = abi(step.target);
      requireValue(Array.isArray(step.args) && !fun.match(FLASH_CALL) && !FRAMEWORK_PACKAGES.has(pkg), 'Invalid flash loan');
      return abi(step.target).join('::');
    });
    requireValue(borrowTarget !== repayTarget, 'Invalid flash loan');
    reserved.add(borrowTarget);
    reserved.add(repayTarget);
    const lender = input(loan.lender);
    loanObjects.add(normalizeAddress(loan.lender.objectId));
    const fill = (step, tokens) => {
      const used = new Set();
      const args = step.args.map((arg) => {
        if (typeof arg !== 'string') return input(arg);
        requireValue(Object.hasOwn(tokens, arg) && !used.has(arg), 'Invalid flash-loan call arguments');
        used.add(arg);
        return tokens[arg];
      });
      requireValue(used.size === Object.keys(tokens).length, 'Invalid flash-loan call arguments');
      return args;
    };
    const at = call(loan.borrow.target, loan.borrow.typeArgs ?? [], fill(loan.borrow, { $lender: lender, $amount: pure('u64', principal) }));
    return {
      at,
      owedArg: null,
      owed: principal + fee,
      repay: (part) => call(loan.repay.target, loan.repay.typeArgs ?? [],
        fill(loan.repay, { $lender: lender, $repayCoin: part, $receipt: { result: at, index: 1 } })),
    };
  });
  requireValue(total === amount && owed + minimum <= U64_MAX, 'Flash-loan amounts do not match the borrow');
  const first = { result: taken[0].at, index: 0 };
  if (taken.length > 1) add({ kind: 'MergeCoins', destination: first, sources: taken.slice(1).map((t) => ({ result: t.at, index: 0 })) });
  const stageCall = (target, typeArgs, args) => {
    requireValue(!reserved.has(abi(target).join('::')), 'Flash-loan receipt calls belong to the composer');
    return call(target, typeArgs, args);
  };
  const stageInput = (arg) => {
    requireValue(arg?.kind === 'pure' || !loanObjects.has(normalizeAddress(arg?.objectId)),
      'A route stage may not use a flash-loan lender object');
    return input(arg);
  };
  const { coin, type } = legs.reduce((previous, stage) => stageCoin(stage, previous, stageCall, stageInput),
    { coin: first, type: assetType });
  requireValue(sameType(assetType, type), 'Route asset does not match repayment asset');
  const repaidAt = taken.map((loan) => loan.repay(split(coin, loan.owedArg ?? pure('u64', loan.owed))));
  taken.forEach((loan, i) => {
    const uses = ptb.commands.flatMap((command, at) => commandArgs(command)
      .filter((arg) => arg.result === loan.at && arg.index === 1).map(() => at));
    requireValue(uses.length === 1 && uses[0] === repaidAt[i], 'Unreturned flash-loan receipt');
  });
  // Splitting and merging makes the profit floor an on-chain abort condition.
  const floor = split(coin, pure('u64', minimum));
  add({ kind: 'MergeCoins', destination: coin, sources: [floor] });
  ptb.profitResult = call('0x2::coin::value', [assetType], [coin]);
  add({ kind: 'TransferObjects', objects: [coin], address: pure('address', treasury) });
  validateHotPotatoBalance(ptb);
  return ptb;
}

export function buildDeepBookLstArbPtb(options) {
  const { protocol, dex, direction, conversion, swap } = options ?? {};
  requireValue(LSTS.includes(protocol) && DEXES.includes(dex), 'Unsupported Sui LST or DEX');
  requireValue(['discount', 'premium'].includes(direction), 'Invalid LST arbitrage direction');
  const lst = direction === 'discount' ? conversion?.inputType : conversion?.outputType;
  requireValue(!sameType(lst, SUI_TYPE), 'Invalid LST route asset');
  const sui = direction === 'discount' ? conversion.outputType : conversion.inputType;
  requireValue(sameType(sui, SUI_TYPE), 'LST conversion must use SUI');
  const legs = direction === 'discount' ? [swap, conversion] : [conversion, swap];
  return buildFlashPtb(options, legs);
}

export function buildLendingLiquidationPtb(options) {
  const { protocol, liquidation, unwind, action = 'liquidation' } = options ?? {};
  requireValue(LENDERS.includes(protocol), 'Unsupported Sui lending protocol');
  requireValue(action === 'liquidation' || (protocol === 'bucket_v2' && action === 'psm'), 'Invalid lending action');
  requireValue(Array.isArray(unwind) && unwind.length >= 1 && unwind.length <= 3, 'Invalid collateral unwind');
  return buildFlashPtb(options, [liquidation, ...unwind]);
}

export function suiGasMist(gas) {
  return exactUint(gas?.computationCost, 'computation cost', 1n) +
    exactUint(gas?.storageCost, 'storage cost') - exactUint(gas?.storageRebate, 'storage rebate');
}

export function evaluateShioBid({ grossEdgeMist, gasMist, minNetProfitMist, bidBps }) {
  const gross = exactUint(grossEdgeMist, 'gross edge', 1n);
  const floor = exactUint(minNetProfitMist, 'minimum net profit', 1n);
  const bps = exactUint(bidBps, 'Shio bid bps', 0n, BPS);
  requireValue(typeof gasMist === 'bigint' && gasMist >= -U64_MAX && gasMist <= 2n * U64_MAX,
    'Invalid net gas cost');
  const directNet = gross - gasMist;
  const requested = gross * bps / BPS;
  const cap = directNet > floor ? directNet - floor : 0n;
  const bidMist = requested < cap ? requested : cap;
  return { bidMist, capped: bidMist < requested, netMist: directNet - bidMist };
}

export function evaluatePtbProfitability(options) {
  try {
    const { grossEdgeMist, gasUsed, minNetProfitMist, shioBidBps = 0n,
      nowMs, checkpointMs, oracleMs, maxAgeMs } = options;
    const now = epochMs(nowMs);
    const checkpointAge = now - epochMs(checkpointMs);
    const oracleAge = now - epochMs(oracleMs);
    const maxAge = epochMs(maxAgeMs);
    if (checkpointAge < 0 || checkpointAge > maxAge) return { ok: false, reason: 'STALE_CHECKPOINT' };
    if (oracleAge < 0 || oracleAge > maxAge) return { ok: false, reason: 'STALE_ORACLE' };
    const gasMist = suiGasMist(gasUsed);
    const gross = exactUint(grossEdgeMist, 'gross edge', 1n);
    const floor = exactUint(minNetProfitMist, 'minimum net profit', 1n);
    const directNetMist = gross - gasMist;
    const shio = evaluateShioBid({ grossEdgeMist: gross, gasMist, minNetProfitMist: floor, bidBps: shioBidBps });
    const ok = directNetMist >= floor;
    return { ok, reason: ok ? 'PROFITABLE' : 'NET_PROFIT_BELOW_MINIMUM', gasMist, directNetMist,
      shio, shioNetMist: shio.netMist };
  } catch {
    return { ok: false, reason: 'INVALID_PROFIT_INPUT' };
  }
}

// -----------------------------------------------------------------------------------------------------------------
// Wave 68: deterministic multi-lender split-route flashloan PTB compiler (zero custom Move contracts).
//
// Compiles an exact-BigInt `optimizeSuiFlashloan` result plus declarative, allowlisted on-chain Move descriptors
// into a `{ inputs, commands }` PTB and its canonical BCS `TransactionKind` bytes:
//
//   borrow_i(lender_i, amount_i) -> (Coin<T>, Receipt_i)          one per lender, receipts kept apart
//   MergeCoins(coin_0, [coin_1..])                                  multi-lender principal
//   per hop: SplitCoins(coin, [a_0..a_{k-2}]) -> swap_j(pool_j, part_j) -> MergeCoins(out_0, [out_1..])
//   per lender: SplitCoins(settle, [repay_i]) -> repay_i(lender_i, part, Receipt_i)    every receipt consumed once
//   SplitCoins(settle, [minProfit]) -> MergeCoins(settle, [floor])  on-chain profit floor (aborts below it)
//   0x2::coin::value<T>(settle)                                     dev-inspect profit read-back
//   TransferObjects([settle], treasury)                             remaining profit to the cold treasury only
//
// Every invariant is checked before a single byte is encoded; any failure throws `SuiPtbCompileError` with a
// stable `code` and never echoes caller values.
// -----------------------------------------------------------------------------------------------------------------

export const OPTIMIZED_PTB_SCHEMA = 'apex.sui_mev_bot.optimized_flashloan_ptb.v1';
export const MAX_PTB_INPUTS = 2048;
const MAX_LOANS = 8;
const MAX_HOP_ALLOCATIONS = 16;

export class SuiPtbCompileError extends Error {
  constructor(code) {
    super('PTB_COMPILE_REJECTED:' + code);
    this.name = 'SuiPtbCompileError';
    this.code = code;
  }
}

function compileCheck(condition, code) {
  if (!condition) throw new SuiPtbCompileError(code);
}

function compileGuard(code, fn) {
  try {
    return fn();
  } catch (err) {
    if (err instanceof SuiPtbCompileError) throw err;
    throw new SuiPtbCompileError(code);
  }
}

function strictBigInt(value, code, minimum = 0n) {
  return compileGuard(code, () => exactUint(typeof value === 'number' && Number.isSafeInteger(value)
    ? BigInt(value) : value, code, minimum));
}

function objectKey(value) {
  return typeof value === 'string' && /^0x[a-f0-9]{1,64}$/i.test(value.trim()) ? normalizeAddress(value.trim()) : null;
}

function descriptorList(value, code) {
  if (Array.isArray(value)) return value;
  compileCheck(value && typeof value === 'object', code);
  return Object.entries(value).map(([key, entry]) => ({ key, ...entry }));
}

/**
 * @param {object} options
 * @param {object} options.optimization     `optimizeSuiFlashloan(...).best` (or `{ loans: [...], cycle }` for an
 *                                          explicit multi-lender borrow); exact BigInt amounts only.
 * @param {object} options.routeDescriptors `{ coinType, lenders: [...], pools: [...], slippageBps? }`.
 * @param {string} options.treasury         cold profit recipient (distinct from `operator`).
 * @param {bigint|string} options.minProfitMist  on-chain profit floor in `coinType` base units (> 0).
 * @param {Iterable<string>} options.allowedPackages  verified Move package allowlist (non-empty).
 * @param {string} [options.operator]       hot signer address; the treasury may never equal it.
 */
export function buildOptimizedFlashloanPtb({
  optimization, routeDescriptors, treasury, minProfitMist, allowedPackages, operator = null,
} = {}) {
  compileCheck(optimization && typeof optimization === 'object', 'OPTIMIZATION_REQUIRED');
  compileCheck(routeDescriptors && typeof routeDescriptors === 'object' && !Array.isArray(routeDescriptors),
    'ROUTE_DESCRIPTORS_REQUIRED');

  // --- Recipient & allowlist ---------------------------------------------------------------------------------
  const treasuryNorm = compileGuard('TREASURY_INVALID', () => normalizeAddress(treasury));
  compileCheck(BigInt(treasuryNorm) > 0n, 'TREASURY_INVALID');
  if (operator !== null && operator !== undefined) {
    const operatorNorm = compileGuard('OPERATOR_INVALID', () => normalizeAddress(operator));
    compileCheck(operatorNorm !== treasuryNorm, 'PROFIT_RECIPIENT_NOT_TREASURY');
  }
  if (routeDescriptors.profitRecipient !== undefined) {
    const recipient = compileGuard('PROFIT_RECIPIENT_NOT_TREASURY', () => normalizeAddress(routeDescriptors.profitRecipient));
    compileCheck(recipient === treasuryNorm, 'PROFIT_RECIPIENT_NOT_TREASURY');
  }
  compileCheck(allowedPackages && typeof allowedPackages[Symbol.iterator] === 'function', 'PACKAGE_ALLOWLIST_REQUIRED');
  const allowed = new Set();
  for (const pkg of allowedPackages) {
    const norm = compileGuard('PACKAGE_ALLOWLIST_INVALID', () => normalizeAddress(String(pkg)));
    compileCheck(BigInt(norm) > 3n, 'PACKAGE_ALLOWLIST_INVALID');
    allowed.add(norm);
  }
  compileCheck(allowed.size > 0, 'PACKAGE_ALLOWLIST_REQUIRED');
  const minimum = strictBigInt(minProfitMist, 'MIN_PROFIT_REQUIRED', 1n);

  // Canonical form only (no whitespace / short-address aliases) in assetType and the coin::value read-back.
  const coinType = compileGuard('COIN_TYPE_INVALID', () => {
    typeTag(routeDescriptors.coinType);
    return formatTypeTag(routeDescriptors.coinType);
  });

  function moveTarget(target, code) {
    const [pkg, mod, fun] = compileGuard(code, () => abi(target));
    compileCheck(allowed.has(pkg), 'UNALLOWLISTED_PACKAGE');
    return { target: `${pkg}::${mod}::${fun}`, fun };
  }

  function typeArgList(value, code) {
    compileCheck(value === undefined || (Array.isArray(value) && value.length <= 16), code);
    const list = value ?? [];
    for (const type of list) compileGuard(code, () => typeTag(type));
    return [...list];
  }

  // --- Loans (one or more lenders) ---------------------------------------------------------------------------
  const rawLoans = Array.isArray(optimization.loans) ? optimization.loans : [optimization];
  compileCheck(rawLoans.length >= 1 && rawLoans.length <= MAX_LOANS, 'LOAN_COUNT_INVALID');
  const lenderDescriptors = descriptorList(routeDescriptors.lenders, 'LENDER_DESCRIPTORS_REQUIRED');
  const usedLenderObjects = new Set();
  const loans = rawLoans.map((loan) => {
    compileCheck(loan && typeof loan === 'object', 'LOAN_INVALID');
    const borrowAmount = strictBigInt(loan.borrowAmount, 'BORROW_AMOUNT_INVALID', 1n);
    const flashFee = strictBigInt(loan.flashFee ?? 0n, 'FLASH_FEE_INVALID');
    const repayAmount = borrowAmount + flashFee;
    if (loan.repayment !== undefined) {
      compileCheck(strictBigInt(loan.repayment, 'REPAY_AMOUNT_INVALID', 1n) === repayAmount, 'REPAY_AMOUNT_MISMATCH');
    }
    compileCheck(repayAmount <= U64_MAX, 'REPAY_AMOUNT_INVALID');
    const poolKey = objectKey(loan.poolId);
    const lenderId = typeof loan.lenderId === 'string' ? loan.lenderId : null;
    const matches = lenderDescriptors.filter((d) => {
      const objectId = objectKey(d?.object?.objectId);
      if (poolKey !== null) return objectId === poolKey;
      return lenderId !== null && (d?.lenderId === lenderId || d?.key === lenderId);
    });
    compileCheck(matches.length === 1, 'LENDER_DESCRIPTOR_MISSING');
    const d = matches[0];
    compileCheck(typeof d.repayTarget === 'string' && d.repayTarget.length > 0, 'LENDER_REPAY_DESCRIPTOR_MISSING');
    compileCheck(d.object?.kind === undefined || d.object.kind === 'shared', 'LENDER_OBJECT_INVALID');
    compileCheck(d.object && d.object.mutable === true, 'LENDER_OBJECT_INVALID');
    const object = { kind: 'shared', objectId: d.object.objectId,
      initialSharedVersion: d.object.initialSharedVersion, mutable: true };
    const objectId = objectKey(object.objectId);
    compileCheck(objectId !== null && !usedLenderObjects.has(objectId), 'LENDER_OBJECT_INVALID');
    usedLenderObjects.add(objectId);
    compileCheck(d.coinType === undefined || compileGuard('COIN_TYPE_MISMATCH', () => sameType(d.coinType, coinType)),
      'COIN_TYPE_MISMATCH');
    const borrow = moveTarget(d.borrowTarget, 'BORROW_TARGET_INVALID');
    const repay = moveTarget(d.repayTarget, 'REPAY_TARGET_INVALID');
    compileCheck(borrow.target !== repay.target, 'REPAY_TARGET_INVALID');
    return {
      borrowAmount, flashFee, repayAmount, object, objectId,
      borrowTarget: borrow.target, repayTarget: repay.target,
      typeArgs: typeArgList(d.typeArgs, 'LENDER_TYPE_ARGS_INVALID'),
      borrowArgs: d.borrowArgs ?? ['$object', '$amount'],
      repayArgs: d.repayArgs ?? ['$object', '$repayCoin', '$receipt'],
      source: typeof loan.source === 'string' ? loan.source : null,
    };
  });
  const totalBorrow = loans.reduce((sum, loan) => sum + loan.borrowAmount, 0n);
  const totalRepay = loans.reduce((sum, loan) => sum + loan.repayAmount, 0n);
  compileCheck(totalBorrow > 0n && totalBorrow <= U64_MAX, 'BORROW_AMOUNT_INVALID');
  if (Array.isArray(optimization.loans) && optimization.borrowAmount !== undefined) {
    compileCheck(strictBigInt(optimization.borrowAmount, 'BORROW_AMOUNT_INVALID', 1n) === totalBorrow,
      'BORROW_AMOUNT_MISMATCH');
  }

  // --- Route (hops & split allocations) ----------------------------------------------------------------------
  const hops = optimization.cycle?.hopQuotes;
  compileCheck(Array.isArray(hops) && hops.length >= 1 && hops.length <= 4, 'OPTIMIZATION_ROUTE_MISSING');
  const poolDescriptors = descriptorList(routeDescriptors.pools, 'POOL_DESCRIPTORS_REQUIRED');
  const slippageBps = strictBigInt(routeDescriptors.slippageBps ?? 0n, 'SLIPPAGE_INVALID');
  compileCheck(slippageBps < BPS, 'SLIPPAGE_INVALID');
  let hopInType = coinType;
  let quotedOut = 0n;
  const plannedHops = hops.map((hop, hopIndex) => {
    const allocations = hop?.allocations;
    compileCheck(Array.isArray(allocations) && allocations.length >= 1 &&
      allocations.length <= MAX_HOP_ALLOCATIONS, 'SPLIT_ALLOCATIONS_INVALID');
    const legs = allocations.map((alloc) => {
      const amountIn = strictBigInt(alloc?.amountIn, 'SPLIT_ALLOCATIONS_INVALID', 1n);
      const amountOut = strictBigInt(alloc?.amountOut, 'SPLIT_ALLOCATIONS_INVALID', 1n);
      const poolKey = objectKey(alloc?.poolId);
      compileCheck(poolKey !== null, 'POOL_DESCRIPTOR_MISSING');
      const matches = poolDescriptors.filter((d) => objectKey(d?.poolId ?? d?.object?.objectId ?? d?.key) === poolKey);
      compileCheck(matches.length === 1, 'POOL_DESCRIPTOR_MISSING');
      const d = matches[0];
      const swap = moveTarget(d.swapTarget, 'SWAP_TARGET_INVALID');
      compileCheck(!FLASH_CALL.test(swap.fun), 'SWAP_TARGET_INVALID');
      compileCheck(compileGuard('COIN_TYPE_MISMATCH', () => sameType(d.inCoinType, hopInType)), 'COIN_TYPE_MISMATCH');
      compileGuard('COIN_TYPE_MISMATCH', () => typeTag(d.outCoinType));
      const object = d.object ?? { kind: 'shared', objectId: poolKey, initialSharedVersion: d.initialSharedVersion,
        mutable: true };
      compileCheck(object.kind === 'shared' && objectKey(object.objectId) === poolKey, 'POOL_OBJECT_INVALID');
      // A swap pool's reserves change: it must be a mutable shared input (never silently read-only).
      compileCheck(object.mutable === true, 'POOL_OBJECT_NOT_MUTABLE');
      compileCheck(!usedLenderObjects.has(poolKey), 'FLASH_POOL_REUSED_IN_ROUTE');
      const args = d.args ?? ['$object', '$coin'];
      compileCheck(Array.isArray(args), 'SWAP_ARGS_INVALID');
      for (const arg of args) {
        if (arg && typeof arg === 'object' && arg.kind === 'shared') {
          compileCheck(!usedLenderObjects.has(objectKey(arg.objectId)), 'FLASH_POOL_REUSED_IN_ROUTE');
        }
      }
      const outputIndex = d.outputIndex ?? 0;
      const returnCount = d.returnCount ?? 1;
      compileCheck(Number.isInteger(returnCount) && returnCount >= 1 && returnCount <= 16, 'SWAP_OUTPUT_INVALID');
      compileCheck(Number.isInteger(outputIndex) && outputIndex >= 0 && outputIndex < returnCount,
        'SWAP_OUTPUT_INVALID');
      // Move linearity: every sibling return value (Coin<T> has no `drop`) must be explicitly disposed of.
      const extraOutputs = d.extraOutputs ?? [];
      compileCheck(Array.isArray(extraOutputs) && extraOutputs.length === returnCount - 1, 'SWAP_OUTPUT_UNDISPOSED');
      const disposals = extraOutputs.map((extra) => {
        compileCheck(extra && Number.isInteger(extra.index) && extra.index >= 0 && extra.index < returnCount &&
          extra.index !== outputIndex, 'SWAP_OUTPUT_UNDISPOSED');
        compileCheck(['destroy_zero', 'sweep_treasury', 'merge_to_treasury'].includes(extra.action),
          'SWAP_OUTPUT_DISPOSAL_INVALID');
        const extraType = compileGuard('SWAP_OUTPUT_DISPOSAL_INVALID', () => {
          typeTag(extra.coinType);
          return formatTypeTag(extra.coinType);
        });
        return { index: extra.index, action: extra.action, coinType: extraType };
      });
      compileCheck(new Set(disposals.map((x) => x.index)).size === disposals.length, 'SWAP_OUTPUT_UNDISPOSED');
      const zeroCoinType = d.zeroCoinType === undefined ? null
        : compileGuard('SWAP_ARGS_INVALID', () => {
          typeTag(d.zeroCoinType);
          return formatTypeTag(d.zeroCoinType);
        });
      return {
        poolId: poolKey, amountIn, amountOut, minOut: amountOut * (BPS - slippageBps) / BPS,
        target: swap.target, typeArgs: typeArgList(d.typeArgs, 'POOL_TYPE_ARGS_INVALID'),
        args, object, outCoinType: d.outCoinType, outputIndex, returnCount, disposals, zeroCoinType,
      };
    });
    const outType = legs[0].outCoinType;
    for (const leg of legs) {
      compileCheck(compileGuard('COIN_TYPE_MISMATCH', () => sameType(leg.outCoinType, outType)), 'COIN_TYPE_MISMATCH');
    }
    const allocated = legs.reduce((sum, leg) => sum + leg.amountIn, 0n);
    if (hopIndex === 0) {
      // Exact principal conservation: every borrowed base unit is routed, zero dust dropped or invented.
      compileCheck(allocated === totalBorrow, 'SPLIT_ALLOCATION_SUM_MISMATCH');
    } else {
      // Exact conservation between hops: the next hop routes precisely what the previous hop quoted out.
      compileCheck(allocated === strictBigInt(hop.amountIn, 'SPLIT_ALLOCATIONS_INVALID', 1n) &&
        allocated === quotedOut, 'SPLIT_ALLOCATION_SUM_MISMATCH');
    }
    quotedOut = legs.reduce((sum, leg) => sum + leg.amountOut, 0n);
    hopInType = outType;
    return legs;
  });
  compileCheck(compileGuard('COIN_TYPE_MISMATCH', () => sameType(hopInType, coinType)), 'ROUTE_NOT_CYCLIC');
  compileCheck(quotedOut >= totalRepay + minimum, 'OPTIMIZATION_BELOW_PROFIT_FLOOR');
  compileCheck(totalRepay + minimum <= U64_MAX, 'REPAY_AMOUNT_INVALID');

  // --- Encode ------------------------------------------------------------------------------------------------
  const ptb = { inputs: [], commands: [], assetType: coinType, treasury: treasuryNorm, minProfitUnits: minimum };
  const objects = new Map();
  function input(arg) {
    const clean = structuredClone(arg);
    const bytes = compileGuard('PTB_INPUT_INVALID', () => inputBytes(clean));
    if (clean.kind !== 'pure') {
      const id = normalizeAddress(clean.objectId);
      clean.objectId = id;
      const existing = objects.get(id);
      if (existing) {
        if (!bytes.equals(existing.bytes)) {
          // Same shared object requested read-only by one call and mutably by another: one mutable CallArg.
          const prior = ptb.inputs[existing.reference.input];
          compileCheck(clean.kind === 'shared' && prior.kind === 'shared' &&
            exactUint(clean.initialSharedVersion, 'shared object version', 1n) ===
            exactUint(prior.initialSharedVersion, 'shared object version', 1n), 'CONFLICTING_OBJECT_INPUTS');
          prior.mutable = true;
          existing.bytes = inputBytes(prior);
        }
        return existing.reference;
      }
      objects.set(id, { bytes, reference: { input: ptb.inputs.length } });
    }
    compileCheck(ptb.inputs.length < MAX_PTB_INPUTS, 'PTB_INPUT_LIMIT');
    return { input: ptb.inputs.push(clean) - 1 };
  }
  function add(command) {
    compileCheck(ptb.commands.length < COMMAND_LIMIT, 'PTB_COMMAND_LIMIT');
    return ptb.commands.push(command) - 1;
  }
  const pure = (type, value) => input({ kind: 'pure', type, value });
  function expandArgs(template, tokens, required, code) {
    compileCheck(Array.isArray(template) && template.length <= 32, code);
    const seen = new Map(required.map((token) => [token, 0]));
    const args = template.map((arg) => {
      if (typeof arg === 'string') {
        compileCheck(Object.hasOwn(tokens, arg), code);
        if (seen.has(arg)) seen.set(arg, seen.get(arg) + 1);
        return tokens[arg]();
      }
      compileCheck(arg && typeof arg === 'object' && ['shared', 'pure'].includes(arg.kind), code);
      return input(arg);
    });
    for (const count of seen.values()) compileCheck(count === 1, code);
    return args;
  }

  // 1. Borrow from every lender; coin parts and hot-potato receipts stay in separate slots.
  const receipts = loans.map((loan) => {
    const args = expandArgs(loan.borrowArgs, {
      $object: () => input(loan.object),
      $amount: () => pure('u64', loan.borrowAmount),
    }, ['$object', '$amount'], 'BORROW_ARGS_INVALID');
    const at = add({ kind: 'MoveCall', target: loan.borrowTarget, typeArgs: [...loan.typeArgs], args });
    return { coin: { result: at, index: 0 }, receipt: { result: at, index: 1 } };
  });
  let coin = receipts[0].coin;
  if (receipts.length > 1) {
    add({ kind: 'MergeCoins', destination: coin, sources: receipts.slice(1).map((r) => r.coin) });
  }

  // 2. Split-route hops: exact SplitCoins for legs 0..k-2, remainder to leg k-1, merge outputs.
  for (const legs of plannedHops) {
    const parts = [];
    if (legs.length > 1) {
      const at = add({ kind: 'SplitCoins', coin,
        amounts: legs.slice(0, -1).map((leg) => pure('u64', leg.amountIn)) });
      legs.slice(0, -1).forEach((_, index) => parts.push({ result: at, index }));
    }
    parts.push(coin);
    const outputs = legs.map((leg, index) => {
      const args = expandArgs(leg.args, {
        $object: () => input(leg.object),
        $coin: () => parts[index],
        $amountIn: () => pure('u64', leg.amountIn),
        $minOut: () => pure('u64', leg.minOut),
        $zeroCoin: () => {
          compileCheck(leg.zeroCoinType !== null, 'SWAP_ARGS_INVALID');
          return { result: add({ kind: 'MoveCall', target: '0x2::coin::zero', typeArgs: [leg.zeroCoinType], args: [] }) };
        },
      }, ['$object', '$coin'], 'SWAP_ARGS_INVALID');
      const at = add({ kind: 'MoveCall', target: leg.target, typeArgs: [...leg.typeArgs], args });
      for (const extra of leg.disposals) {
        const sibling = { result: at, index: extra.index };
        if (extra.action === 'destroy_zero') {
          add({ kind: 'MoveCall', target: '0x2::coin::destroy_zero', typeArgs: [extra.coinType], args: [sibling] });
        } else {
          add({ kind: 'TransferObjects', objects: [sibling], address: pure('address', treasuryNorm) });
        }
      }
      return { result: at, index: leg.outputIndex };
    });
    if (outputs.length > 1) add({ kind: 'MergeCoins', destination: outputs[0], sources: outputs.slice(1) });
    coin = outputs[0];
  }

  // 3. Repay every lender with its exact repayment, consuming its own receipt.
  loans.forEach((loan, index) => {
    const part = { result: add({ kind: 'SplitCoins', coin, amounts: [pure('u64', loan.repayAmount)] }), index: 0 };
    const args = expandArgs(loan.repayArgs, {
      $object: () => input(loan.object),
      $repayCoin: () => part,
      $receipt: () => receipts[index].receipt,
    }, ['$object', '$repayCoin', '$receipt'], 'REPAY_ARGS_INVALID');
    add({ kind: 'MoveCall', target: loan.repayTarget, typeArgs: [...loan.typeArgs], args });
  });

  // 4. On-chain profit floor, profit read-back, and transfer of the remainder to the cold treasury only.
  const floor = { result: add({ kind: 'SplitCoins', coin, amounts: [pure('u64', minimum)] }), index: 0 };
  add({ kind: 'MergeCoins', destination: coin, sources: [floor] });
  ptb.profitResult = add({ kind: 'MoveCall', target: '0x2::coin::value', typeArgs: [coinType], args: [coin] });
  add({ kind: 'TransferObjects', objects: [coin], address: pure('address', treasuryNorm) });

  // 5. Hot-potato audit: each receipt referenced exactly once, by its own lender's repay call.
  const receiptUse = new Map(receipts.map((r) => [r.receipt.result, []]));
  ptb.commands.forEach((command, at) => {
    const args = command.kind === 'MoveCall' ? command.args
      : command.kind === 'SplitCoins' ? [command.coin, ...command.amounts]
        : command.kind === 'MergeCoins' ? [command.destination, ...command.sources]
          : [...command.objects, command.address];
    for (const arg of args) {
      if (receiptUse.has(arg?.result) && arg.index === 1) receiptUse.get(arg.result).push(at);
    }
  });
  loans.forEach((loan, index) => {
    const uses = receiptUse.get(receipts[index].receipt.result);
    compileCheck(uses.length === 1 && ptb.commands[uses[0]].target === loan.repayTarget &&
      uses[0] > receipts[index].receipt.result, 'DANGLING_HOT_POTATO_RECEIPT');
  });

  const bytes = compileGuard('PTB_ENCODE_FAILED', () => encodePtb(ptb));
  const sharedObjects = ptb.inputs.filter((inp) => inp.kind === 'shared')
    .map((inp) => [inp.objectId, exactUint(inp.initialSharedVersion, 'shared object version', 1n), inp.mutable])
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  ptb.compiled = Object.freeze({
    schema: OPTIMIZED_PTB_SCHEMA,
    lenderCount: loans.length,
    hopCount: plannedHops.length,
    splitLegCount: plannedHops.reduce((n, legs) => n + (legs.length > 1 ? legs.length : 0), 0),
    totalBorrow,
    totalRepay,
    quotedOut,
  });
  return Object.freeze({ ptb, bytes, sharedObjects, commandCount: ptb.commands.length, inputCount: ptb.inputs.length });
}
