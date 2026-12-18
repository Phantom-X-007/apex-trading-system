// W69: one machine under two IP spellings is ONE provider. rpcProviderKey used to return an IP literal's hostname as
// its identity, so https://10.1.2.3 and https://[::ffff:10.1.2.3] (the same host) were two "distinct providers", and so
// were 127.0.0.1 / 127.0.0.2 / [::1] / localhost. canonicalIpIdentity is the one rule; offline, pure, no DNS.
import assert from "node:assert/strict";
import test from "node:test";

import { LOOPBACK_PROVIDER_IDENTITY, canonicalIpIdentity, rpcProviderKey } from "../../evm_rpc.mjs";
import { armedChainRpcHostProblems } from "../../keeper_runner.mjs";

const key = (host) => rpcProviderKey(`https://${host}/`);

test("IP literal table: embedded IPv4 forms are that IPv4 host; every loopback form is one identity", () => {
  const table = [
    ["10.1.2.3", "10.1.2.3"],
    ["[::ffff:10.1.2.3]", "10.1.2.3"], // IPv4-mapped (URL gives [::ffff:a01:203])
    ["[64:ff9b::10.1.2.3]", "10.1.2.3"], // NAT64 well-known prefix
    ["[::10.1.2.3]", "10.1.2.3"], // IPv4-compatible (deprecated)
    ["[0:0:0:0:0:FFFF:0A01:0203]", "10.1.2.3"], // upper-case, zero-padded mapped form
    ["167838211", "10.1.2.3"], // decimal IPv4 (normalised by the URL parser)
    ["0xa010203", "10.1.2.3"], // hex IPv4
    ["0xa.1.2.3", "10.1.2.3"],
    ["127.0.0.1", LOOPBACK_PROVIDER_IDENTITY],
    ["127.0.0.2", LOOPBACK_PROVIDER_IDENTITY],
    ["127.255.255.254", LOOPBACK_PROVIDER_IDENTITY],
    ["2130706433", LOOPBACK_PROVIDER_IDENTITY], // decimal 127.0.0.1
    ["[::1]", LOOPBACK_PROVIDER_IDENTITY],
    ["[0:0:0:0:0:0:0:1]", LOOPBACK_PROVIDER_IDENTITY],
    ["[::ffff:127.0.0.1]", LOOPBACK_PROVIDER_IDENTITY],
    ["[::ffff:127.9.8.7]", LOOPBACK_PROVIDER_IDENTITY],
    ["[64:ff9b::127.0.0.1]", LOOPBACK_PROVIDER_IDENTITY],
    ["[::127.0.0.2]", LOOPBACK_PROVIDER_IDENTITY],
    ["localhost", LOOPBACK_PROVIDER_IDENTITY],
    ["LOCALHOST.", LOOPBACK_PROVIDER_IDENTITY],
    ["0.0.0.0", "0.0.0.0"], // the unspecified addresses are their own identities, not loopback
    ["[::]", "[::]"],
    ["[2001:4860:4860::8888]", "[2001:4860:4860::8888]"], // a public IPv6
    ["[2001:4860:4860:0000:0000:0000:0000:8888]", "[2001:4860:4860::8888]"],
    ["[2001:4860:4860:0:0:0:0:8888]", "[2001:4860:4860::8888]"],
    ["[2001:4860:4860::8888]:8545", "[2001:4860:4860::8888]"], // port ignored
    ["[::ffff:10.1.2.3]:443", "10.1.2.3"],
    ["10.1.2.3.", "10.1.2.3"], // trailing dot ignored
  ];
  for (const [host, want] of table) assert.equal(key(host), want, host);
  assert.equal(rpcProviderKey("https://[::ffff:10.1.2.3]:8545/v1/KEY?x=1"), rpcProviderKey("http://10.1.2.3/other"), "path / port / scheme ignored");
  assert.notEqual(key("10.1.2.3"), key("10.1.2.4"), "two IPv4 hosts stay two");
  assert.notEqual(key("[::ffff:10.1.2.3]"), key("[::ffff:10.1.2.4]"));
  assert.notEqual(key("[2001:db8::1]"), key("[2001:db8::2]"), "two IPv6 hosts stay two");
  assert.notEqual(key("[2001:db8::a01:203]"), key("10.1.2.3"), "an IPv6 outside the embedding prefixes is not an IPv4 host");
  // domain names and reserved fixture names are unchanged
  assert.equal(key("a.base.quiknode.pro"), "quiknode.pro");
  assert.equal(key("rpc.live.invalid"), "rpc.live.invalid");
  assert.equal(key("a.localhost"), "a.localhost", "*.localhost keeps its full hostname");
  assert.notEqual(key("a.localhost"), key("b.localhost"));
});

test("canonicalIpIdentity: null for non-IP input; accepts URL-normalised and unbracketed forms; never throws", () => {
  for (const x of [null, undefined, 1, {}, "", "localhost", "rpc.example", "1.2.3", "1.2.3.256", "01.2.3.4", "[::ffff:1.2.3.256]", "[1::2::3]",
    "[1:2:3:4:5:6:7:8:9]", "[1:2:3:4:5:6:7]", "[g::1]", "[12345::1]", "[::1%eth0]", "[]", "[:]", ":::", "[::1.2.3.4:5]", "[1.2.3.4::]"]) {
    assert.equal(canonicalIpIdentity(x), null, String(x));
  }
  assert.equal(canonicalIpIdentity("[::ffff:a01:203]"), "10.1.2.3");
  assert.equal(canonicalIpIdentity("::ffff:10.1.2.3"), "10.1.2.3");
  assert.equal(canonicalIpIdentity("[1:2:3:4:5:6:7::]"), "[1:2:3:4:5:6:7:0]", "a single zero group is never \"::\"");
  assert.equal(canonicalIpIdentity("[1:0:0:2:0:0:0:3]"), "[1:0:0:2::3]", "the longest zero run is compressed");
  assert.equal(canonicalIpIdentity("[1:0:0:2:0:0:3:4]"), "[1::2:0:0:3:4]", "the first of two equal runs is compressed");
  const rnd = mulberry32(0xa11ce);
  const alphabet = "0123456789abcdefABCDEF:.[]%-x ";
  for (let i = 0; i < 20_000; i++) {
    const s = Array.from({ length: Math.floor(rnd() * 48) }, () => alphabet[Math.floor(rnd() * alphabet.length)]).join("");
    const out = canonicalIpIdentity(s); // must not throw
    assert.ok(out === null || typeof out === "string", s);
  }
});

test("property: a.b.c.d, [::ffff:a.b.c.d], [::a.b.c.d] and [64:ff9b::a.b.c.d] are one identity; IPv6 identity is stable", () => {
  const rnd = mulberry32(0x1d3a7);
  const byte = () => (rnd() < 0.1 ? [0, 127, 255][Math.floor(rnd() * 3)] : Math.floor(rnd() * 256));
  for (let i = 0; i < 5_000; i++) {
    const q = [byte(), byte(), byte(), byte()].join(".");
    const want = key(q);
    assert.equal(want, q.startsWith("127.") ? LOOPBACK_PROVIDER_IDENTITY : q, q);
    assert.equal(key(`[::ffff:${q}]`), want, `mapped ${q}`);
    assert.equal(key(`[64:ff9b::${q}]`), want, `nat64 ${q}`);
    if (q !== "0.0.0.0" && q !== "0.0.0.1") assert.equal(key(`[::${q}]`), want, `compatible ${q}`);
  }
  const group = () => (rnd() < 0.4 ? 0 : Math.floor(rnd() * 65536));
  for (let i = 0; i < 5_000; i++) {
    const g = Array.from({ length: 8 }, group);
    const embeds = (g.slice(0, 5).every((x) => x === 0) && (g[5] === 0 || g[5] === 0xffff)) || (g[0] === 0x64 && g[1] === 0xff9b && g.slice(2, 6).every((x) => x === 0));
    if (embeds) continue;
    const text = g.map((x) => x.toString(16).toUpperCase().padStart(4, "0")).join(":");
    const id = key(`[${text}]`);
    assert.equal(id, new URL(`https://[${text}]/`).hostname, `URL-canonical ${text}`);
    assert.equal(key(id), id, `stable under re-parsing ${text}`);
    assert.equal(canonicalIpIdentity(text), id, `unbracketed ${text}`);
  }
});

test("armed preflight: one host under two IP spellings, or two loopback forms, is ONE read RPC host", () => {
  const armed = (urls) => ({ chains: new Map([[1, { chainId: 1, readRpcUrls: urls }]]) });
  const one = /^ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS: chain 1: 1 distinct read RPC host\(s\)/;
  assert.match(armedChainRpcHostProblems(armed(["https://10.1.2.3/", "https://[::ffff:10.1.2.3]/"]))[0], one);
  assert.match(armedChainRpcHostProblems(armed(["https://10.1.2.3/", "https://[64:ff9b::a01:203]/"]))[0], one);
  assert.match(armedChainRpcHostProblems(armed(["http://127.0.0.1:8545", "http://127.0.0.2:8545", "http://[::1]:8545", "http://localhost:8546"]))[0], one);
  assert.deepEqual(armedChainRpcHostProblems(armed(["https://10.1.2.3/", "https://[::ffff:10.1.2.4]/"])), [], "two hosts stay two");
});

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
