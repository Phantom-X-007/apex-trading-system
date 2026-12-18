// W69: meme_jito's own rpcProviderKey applies keepers_evm's one IP-literal rule (canonicalIpIdentity, imported): one
// machine under two IP spellings, or two loopback forms, is ONE provider. Parity: on every IP literal both
// implementations give the same identity.
import assert from 'node:assert/strict';
import test from 'node:test';

import { ReadOnlyRpc, rpcProviderKey } from '../../meme_rpc_jito.mjs';
import { rpcProviderKey as evmRpcProviderKey } from '../../../keepers_evm/evm_rpc.mjs';
import { createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { ENV0 } from './w69_meme_stream_fixture.mjs';

const TABLE = [
  '10.1.2.3', '[::ffff:10.1.2.3]', '[64:ff9b::10.1.2.3]', '[::10.1.2.3]', '[0:0:0:0:0:FFFF:0A01:0203]', '167838211', '0xa010203',
  '127.0.0.1', '127.0.0.2', '[::1]', '[::ffff:127.0.0.1]', '[64:ff9b::7f00:1]', 'localhost', '0.0.0.0', '[::]',
  '[2001:4860:4860::8888]', '[2001:4860:4860:0:0:0:0:8888]', '10.1.2.3.', '[::ffff:10.1.2.3]:8899',
];

test('parity: meme_jito and keepers_evm give every IP literal the same identity (table + random IPv4 / IPv6)', () => {
  const hosts = [...TABLE];
  let a = 0x5eed;
  const rnd = () => ((a = (Math.imul(a, 1103515245) + 12345) >>> 0) / 4294967296);
  for (let i = 0; i < 2_000; i++) {
    const q = Array.from({ length: 4 }, () => Math.floor(rnd() * 256)).join('.');
    hosts.push(q, `[::ffff:${q}]`, `[64:ff9b::${q}]`, `[::${q}]`);
    hosts.push(`[${Array.from({ length: 8 }, () => (rnd() < 0.4 ? 0 : Math.floor(rnd() * 65536)).toString(16)).join(':')}]`);
  }
  for (const h of hosts) assert.equal(rpcProviderKey(`https://${h}/k`), evmRpcProviderKey(`https://${h}/k`), h);
  assert.equal(rpcProviderKey('https://[::ffff:10.1.2.3]/'), '10.1.2.3');
  assert.equal(rpcProviderKey('http://localhost:8899'), rpcProviderKey('http://[::1]:8899'));
});

test('ReadOnlyRpc / relay start: one machine under two IP forms is one provider and evidence start refuses', () => {
  const start = (urls) => createPumpRelayStreamFactory({ env: { ...ENV0, MEME_JITO_RPC_URLS: urls } });
  for (const urls of [['https://10.1.2.3/k', 'https://[::ffff:10.1.2.3]/k'], ['http://127.0.0.1:8899', 'http://[::1]:8899', 'http://localhost:8899']]) {
    assert.equal(new ReadOnlyRpc(urls, { env: ENV0 }).providerCount, 1, urls.join(' + '));
    assert.throws(() => start(urls.join(',')), (e) => e.code === 'EVIDENCE_NEEDS_TWO_RPC_HOSTS', urls.join(' + '));
  }
  assert.equal(new ReadOnlyRpc(['https://10.1.2.3/k', 'https://[::ffff:10.1.2.4]/k'], { env: ENV0 }).providerCount, 2, 'two hosts stay two');
});
