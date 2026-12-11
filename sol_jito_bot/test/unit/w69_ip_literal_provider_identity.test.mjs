// W69: one machine under two IP spellings is ONE provider at sol_jito's two-provider gates (providerIdentity rests on
// keepers_evm rpcProviderKey / canonicalIpIdentity). The reviewer's case: one HTTPS server reachable as an IPv4 address and
// as its IPv4-mapped IPv6 form answered every Kamino read and was counted as two providers.
import assert from "node:assert/strict";
import test from "node:test";

import { distinctSolRpcHosts, groupSolRpcProviders, providerIdentity, readQuorumAccountsAtOneSlot } from "../../sol_rpc_safety.mjs";
import { createLiveSolanaRpcClient } from "../../jito_bundle_broadcaster.mjs";
import { klendQuorumProvidersOf } from "../../sol_live_executor.mjs";

const KEY = "11111111111111111111111111111111";

/** One server behind every URL: answers every read identically (a null account at slot 1000). */
function oneServer() {
  const seen = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    seen.push(String(url));
    const result = body.method === "getMultipleAccounts" ? { context: { slot: 1000 }, value: body.params[0].map(() => null) } : null;
    return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) };
  };
  return { fetchImpl, seen };
}

test("providerIdentity / distinctSolRpcHosts: IPv4, its mapped / NAT64 IPv6 forms and loopback forms are one host", () => {
  assert.equal(distinctSolRpcHosts(["https://10.1.2.3/", "https://[::ffff:10.1.2.3]/", "https://[64:ff9b::10.1.2.3]/", "https://[::10.1.2.3]:8899/"]).size, 1);
  assert.equal(distinctSolRpcHosts(["https://127.0.0.1/", "https://127.0.0.2/", "https://[::1]/", "https://[::ffff:127.0.0.1]/", "https://localhost/"]).size, 1);
  assert.equal(distinctSolRpcHosts(["https://10.1.2.3/", "https://[::ffff:10.1.2.4]/"]).size, 2, "two hosts stay two");
  assert.equal(providerIdentity("[::ffff:10.1.2.3]"), "10.1.2.3", "a bare bracketed label is read as https://<it>");
  assert.deepEqual(groupSolRpcProviders(["https://10.1.2.3/", "https://[::ffff:a01:203]/"]).map((g) => g.indices), [[0, 1]], "failover stays inside the one provider");
});

test("Kamino plan read (klendQuorumProvidersOf -> readQuorumAccountsAtOneSlot): one server under two IP forms is refused before any request", async () => {
  for (const urls of [["https://10.1.2.3/", "https://[::ffff:10.1.2.3]/"], ["https://127.0.0.1/", "https://[::1]/"]]) {
    const srv = oneServer();
    const rpc = createLiveSolanaRpcClient({ rpcUrls: urls, fetchImpl: srv.fetchImpl });
    const providers = klendQuorumProvidersOf(rpc, "klend plan read");
    assert.equal(providers.length, 1, urls.join(" + "));
    await assert.rejects(readQuorumAccountsAtOneSlot(providers, [KEY], { label: "klend plan read", retryMs: 0 }), (e) => e.code === "RPC_QUORUM_UNMET" && /PROVIDERS_INSUFFICIENT/.test(e.message));
    assert.deepEqual(srv.seen, [], "nothing was asked");
  }
  // control: two distinct IPv4 hosts (mapped form for one of them) are two providers and the same read succeeds
  const srv = oneServer();
  const rpc = createLiveSolanaRpcClient({ rpcUrls: ["https://10.1.2.3/", "https://[::ffff:10.1.2.4]/"], fetchImpl: srv.fetchImpl });
  const providers = klendQuorumProvidersOf(rpc, "klend plan read");
  assert.equal(providers.length, 2);
  const out = await readQuorumAccountsAtOneSlot(providers, [KEY], { label: "klend plan read", retryMs: 0 });
  assert.equal(BigInt(out.slot), 1000n);
});
