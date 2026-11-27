export const MAINNET_CHAIN_IDENTIFIER = '35834a8a';
const DEFAULT_RPC_URL = 'https://fullnode.mainnet.sui.io:443';
const METHODS = [
  'sui_getChainIdentifier', 'sui_getLatestCheckpointSequenceNumber', 'sui_getCheckpoint',
  'sui_multiGetObjects', 'suix_getDynamicFields', 'sui_getReferenceGasPrice', 'suix_getBalance',
  'sui_devInspectTransactionBlock',
];

export function redactUrl(input) {
  return String(input)
    .replace(/\b[a-z][a-z0-9+.-]*(?:%3a|:)(?:(?:%2f|\\\/|\/){2})[^\s"'<>]+/gi, (match) => {
      if (!/^https?:\/\//i.test(match)) return '[redacted URL]';
      try { return new URL(match).origin; } catch { return '[redacted URL]'; }
    })
    .replace(/(?:\/\/|(?:[a-z0-9-]+\.)+[a-z]{2,}(?=[:/?#]))[^\s"'<>,;]+/gi,
      (match, offset, source) => /https?:$/i.test(source.slice(0, offset)) ? match : '[redacted URL]')
    .replace(/\bBearer\s+[^\s"',;]+/gi, 'Bearer [redacted]')
    .replace(/\b(api[-_]?key|(?:access[-_]?)?token|secret|password|private[-_]?key)(\s*[=:]\s*)[^\s"',;&]+/gi,
      '$1$2[redacted]')
    .replace(/[\x00-\x1f\x7f\u2028\u2029]/g, ' ');
}

function error(message) {
  return new Error(redactUrl(message));
}

function parseEndpoint(value) {
  try {
    const endpoint = new URL(value);
    if (typeof value !== 'string' || !/^https?:\/\//i.test(value) ||
        endpoint.hash || /[\s\\]/.test(value)) throw error('Invalid RPC URL');
    return endpoint;
  } catch {
    throw error('Invalid Sui RPC URL');
  }
}

export function rpcUrlsFromEnv(env = process.env) {
  const raw = env.APEX_SUI_RPC_URLS?.trim() || env.APEX_SUI_RPC_URL?.trim() || DEFAULT_RPC_URL;
  const urls = [...new Set(raw.split(/[\s,]+/).filter(Boolean))];
  if (!urls.length) throw error('Missing Sui RPC URLs');
  for (const url of urls) parseEndpoint(url);
  return urls;
}

function expose(verify, request) {
  return Object.freeze({
    verify,
    ...Object.fromEntries(METHODS.map((method) => [method, (...params) => request(method, params)])),
  });
}

export function makeSuiRpc(url, {
  fetch: fetchImpl = globalThis.fetch, chainIdentifier = MAINNET_CHAIN_IDENTIFIER, timeoutMs = 4000,
} = {}) {
  const endpoint = parseEndpoint(url);
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier) || !Number.isInteger(timeoutMs) ||
      timeoutMs < 1 || timeoutMs > 60_000 || typeof fetchImpl !== 'function') {
    throw error('Invalid Sui RPC options');
  }
  const origin = endpoint.origin;
  const headers = { 'content-type': 'application/json' };
  if (endpoint.username || endpoint.password) {
    try {
      const credentials = [endpoint.username, endpoint.password].map(decodeURIComponent).join(':');
      headers.authorization = 'Basic ' + Buffer.from(credentials).toString('base64');
    } catch {
      throw error('Invalid Sui RPC URL credentials');
    }
    endpoint.username = '';
    endpoint.password = '';
  }

  let requestId = 0;
  let verified;
  async function send(method, params) {
    const id = ++requestId;
    try {
      const response = await fetchImpl(endpoint.href, {
        method: 'POST', headers, redirect: 'error', signal: AbortSignal.timeout(timeoutMs),
        body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      });
      if (!response.ok) throw error('HTTP failure');
      const reply = await response.json();
      if (reply?.jsonrpc !== '2.0' || reply.id !== id || Object.hasOwn(reply, 'error') ||
          !Object.hasOwn(reply, 'result') || reply.result == null) throw error('Invalid RPC reply');
      return reply.result;
    } catch {
      throw error('Sui RPC ' + method + ' failed at ' + origin);
    }
  }

  function verify() {
    verified ??= send('sui_getChainIdentifier', []).then((chain) => {
      if (chain !== chainIdentifier) throw error('Unexpected Sui chain at ' + origin);
      return chain;
    });
    return verified;
  }

  return expose(verify, async (method, params) => {
    const chain = await verify();
    return method === 'sui_getChainIdentifier' ? chain : send(method, params);
  });
}

export function makeFailoverSuiRpc(urls, opts = {}) {
  if (!Array.isArray(urls) || !urls.length) throw error('Missing Sui RPC URLs');
  const endpoints = [...new Set(urls)].map((url) => makeSuiRpc(url, opts));
  let startup;
  let preferred;

  function ready() {
    startup ??= Promise.allSettled(endpoints.map((endpoint) => endpoint.verify())).then((results) => {
      const active = endpoints.filter((_, index) => results[index].status === 'fulfilled');
      if (!active.length) throw error('No Sui RPC endpoints passed startup chain verification');
      return active;
    });
    return startup;
  }

  return expose(async () => (await ready())[0].verify(), async (method, params) => {
    const active = await ready();
    const ordered = preferred ? [preferred, ...active.filter((rpc) => rpc !== preferred)] : active;
    for (const rpc of ordered) {
      try {
        const value = await rpc[method](...params);
        preferred = rpc;
        return value;
      } catch {
        // All endpoints are already chain-verified. Discard untrusted provider errors.
      }
    }
    throw error('Sui RPC ' + method + ' failed on all verified endpoints');
  });
}
