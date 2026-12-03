import { redactUrl } from './sui_rpc.mjs';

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
        requireValue(bytes.equals(existing.bytes), 'Conflicting PTB object inputs');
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
  const pool = input({ ...flash.pool, kind: 'shared' });
  const principal = pure('u64', amount);
  const target = normalizeAddress(flash.packageId) + '::pool::';
  const loan = call(target + 'borrow_flashloan_' + flash.side, typeArgs, [pool, principal]);
  const { coin, type } = legs.reduce((previous, stage) => stageCoin(stage, previous, call, input),
    { coin: { result: loan, index: 0 }, type: assetType });
  requireValue(sameType(assetType, type), 'Route asset does not match repayment asset');
  const repayment = split(coin, principal);
  call(target + 'return_flashloan_' + flash.side, typeArgs, [pool, repayment, { result: loan, index: 1 }]);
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
