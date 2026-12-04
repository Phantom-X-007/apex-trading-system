# W61 A4: Lane B hot-path latency proposals

Status: PROPOSAL (pending owner review). Nothing here is implemented. Each item is a follow-up Lane B PR: one item (or one file) per
PR, labeled `lane-b`, < 300 LOC, with the rejection, reduction and idempotency tests AGENTS.md asks for.

Source of every number: `python scripts/latency_bench.py --full` (apex/latency_bench.py, Wave 61 A4). The run was on the owner's PC
(Windows 11, Python 3.13.2, i9-14900KF), n=600 per stage (n=120 for the millisecond-scale stages). Numbers are p50 wall time per call
in microseconds unless marked otherwise. "Profile" figures are cProfile own-time per call. cProfile slows the code roughly 1.5-2x, so
use them for ranking only. The machine is noisy: p90/p99 vary run to run (one fast-mode run had the HL sign at 246 µs against 307 µs
in the full run). Compare p50 values from the same run.

Every "proposed" number below comes from a prototype that ships in `apex/latency_bench.py` (`proto_*`, path `lane_b_prototypes`). Each
prototype is proven byte-identical to the Lane B code it would replace in `tests/test_wave61_a4_latency_bench.py`. So each change is
a drop-in: same bytes on the wire, same refusals.

## Summary (ranked by expected saving per order)

| # | Where (file:line) | Current p50 | Expected p50 | Saving / order | Kind |
|---:|---|---:|---:|---:|---|
| P1 | `apex/live/deribit_mt5_pred_transports.py:1577` `_index_load`, `:1591` `_index_put`, `:1625` `send`; `apex/fsutil.py:108` `write_durable` | 25,575 µs per Polymarket send (grows with index size) | 1,700-3,300 µs | ~22-24 ms | durable I/O |
| P2 | `apex/live/pooled_http.py:79` `DEFAULT_IDLE_TTL_S` (no pre-warm) | 1,828 µs cold connect on loopback, plus 2 network RTT on a real link | 300 µs (warm keep-alive) | 1.5 ms + 2 RTT on the first order after 20 s idle | transport |
| P3 | `apex/live/live_signers.py:438-451` `HyperliquidL1Signer.sign_l1_action` | 307 µs | 43 µs | ~265 µs | signing |
| P4 | `apex/live/live_signers.py:956-960` `EvmEip1559Signer.sign_transaction` | 670 µs (375 in fast run) | 156 µs (76 in fast run) | ~300-500 µs | signing |
| P5 | `apex/live/live_signers.py:560-566` `PolymarketEip712Signer.sign_order` | 670 µs (362 in fast run) | 220 µs (109 in fast run) | ~250-450 µs | signing |
| P6 | `apex/live/deribit_mt5_pred_transports.py:300` `is_secret_key`, `:305` `scrub` | MT5 roundtrip 721 µs | 627 µs | ~95 µs (MT5), ~10 µs (Deribit) | scrubbing |
| P7 | `apex/live/deribit_mt5_pred_transports.py:390` `_is_link` (9 calls per MT5 roundtrip) | 29 µs per check | 10 µs per check | ~70 µs (MT5) | file checks |
| P8 | `apex/live/deribit_mt5_pred_transports.py:186` `_has_ctl` | 26 µs per 344-char header | 2 µs | ~25 µs (Kalshi: 11 calls per send) | validation |
| P9 | `apex/live/deribit_mt5_pred_transports.py:214` `dumps_exact` | 21.5 µs (Deribit order doc) | 6.5 µs | ~15 µs per doc (MT5 calls it 112x per roundtrip) | serialization |
| P10 | `apex/live/onchain_relay_transports.py:247` `_assert_json_safe` | profile 40-63 µs per bundle | ~15 µs (est., not prototyped) | ~30-45 µs per Jito / Sui / EVM bundle | validation |
| P11 | `apex/core_bridge.py:250` `_contract_matches`, `:263` `_speed_route`, `:2505` `_sk_route` | wrapper 2.8 µs, raw kernel 1.2 µs | ~1.5 µs | ~1.5 µs per kernel call; the native route is slower than the twin for jito_ev / meme_shield / cpmm today | dispatch |
| P12 | `apex/live/live_signers.py:256` `_pack` (HL msgpack) | 11.7 µs (386 isinstance per order) | ~6 µs (est.) | ~6 µs | serialization |
| P13 | `apex/live/cex_signed_transports.py:215` `binance_signed_query` | 9.4 µs | ~4 µs (est.) | ~5 µs | signing |
| P14 | `apex/live/live_signers.py:661` `KalshiRsaPssSigner.sign` | 398 µs | (inherent) | none | n/a |

P6+P7+P8 measured together, by monkeypatching the prototypes into the live module in a scratch run: MT5 roundtrip 721 -> 558 µs,
Deribit send 68.9 -> 52.5 µs, Kalshi send 476 -> 439 µs.

## Details

### P1. Polymarket durable cloid index: O(n) read + rewrite + 4 fsyncs per send

- Where: `PolymarketClobTransport.send` (`apex/live/deribit_mt5_pred_transports.py:1625`) calls `_index_load` once (`:1577`) and
  `_index_put` twice (`:1591`, INTENT before the POST and ACKED/REJECTED after). Each `_index_put` re-reads and re-validates the whole
  file, including `_index_doc_ok` (`:1572`), which checks every entry. It re-serializes every entry with `dumps_exact` and calls
  `fsutil.write_durable(..., backup=True)` (`apex/fsutil.py:108`). That is two `_write_replace` calls (`:76`), each with its own
  fsync, plus an `os.replace`.
- Measured: 4 fsyncs, 7 opens, ~2,000 `dumps_exact` calls and ~17,000 `isinstance` calls per send (full run, index of a few hundred
  entries). p50 is 25,575 µs per send. Cost grows linearly with the number of cloids ever sent, so it gets worse through the day.
- Prototype: `poly_index_put.current` (read + `write_durable` of a 50-entry index) p50 11,508 µs against `poly_index_put.proposed`
  (append one JSONL record + one fsync) p50 1,555 µs.
- Exact change:
  1. Load the index once, at construction, under the existing per-path lock. Keep it as an in-memory dict that is the only reader.
  2. Replace the whole-file rewrite with an append-only journal (`index.jsonl`, one `dumps_exact` record per state change, `O_APPEND`).
  3. fsync the INTENT record before the POST, because that is the never-resend guarantee. Append the ACKED / REJECTED record after the
     answer. Whether that one also fsyncs is the owner's call: without it the send is 1 fsync, with it 2.
  4. On start, replay the journal (last record per cloid wins). A torn last line is ignored only when it is the final, unterminated
     line. Any other damage fails closed (`POLY_INDEX_UNREADABLE`), as today. Compact to a snapshot plus empty journal at start, never
     on the send path.
- Expected: 1.7 ms per send (1 fsync) or 3.3 ms (2 fsyncs), flat in index size.
- Tests the PR needs: crash after INTENT before POST (lookup by order hash resolves it); torn tail; damaged middle line fails closed;
  duplicate cloid is looked up first and never re-signed; two transports on one path serialize; replay equals the old index.

### P2. Keep a warm TLS connection per venue host

- Where: `apex/live/pooled_http.py:79` (`DEFAULT_IDLE_TTL_S = 20.0`) and `PooledMainnetHttpClient` (`:225`). An idle socket is retired
  after 20 s and nothing re-opens it, so the first order after any quiet 20 s pays TCP + TLS 1.3 on the order path.
- Measured on a real TLS 1.3 server on 127.0.0.1: `keepalive_request` p50 300 µs against `cold_connect_request` p50 1,828 µs (p90
  15 ms; the cold path has heavy tails). On a real link the cold path adds two network round trips (TCP SYN/ACK + TLS 1.3), which a
  loopback bench cannot measure. That is the largest real-world latency item here.
- Exact change: add `PooledMainnetHttpClient.prewarm(hosts)`, which opens and parks one verified connection per host (the same
  `_new_connection`, the same SSRF and TLS checks, no request byte written). Call it from the runner at boot. Add a keep-warm tick
  every 15 s (below the TTL) that re-opens a parked connection which is about to expire or was found dead. It must never send a
  request on the order host unless the owner approves an idle read (for example HL `/info` `{"type":"meta"}`).
- Expected: every order at the keep-alive cost (300 µs loopback). Saves 1.5 ms plus 2 RTT on the first order after an idle gap.
- Tests the PR needs: no request bytes on prewarm; a dead parked socket is replaced, never used; network-disabled pool refuses
  prewarm; TTL respected; close() closes parked sockets.

### P3. HL L1 signing without eth_account's typed-data encoder

- Where: `HyperliquidL1Signer.sign_l1_action`, `apex/live/live_signers.py:438`. Line 451 calls
  `Account.sign_typed_data(self._acct.key, ...)`, which rebuilds the EIP-712 encoder and re-derives the public key on every call
  (profile: `secp256k1_ec_pubkey_create` and `secp256k1_keypair_create` run twice per sign).
- Prototype `proto_hl_fast_sign`: 307 -> 43 µs (full run), 246 -> 42 µs (fast run). Byte-identical r, s, v over 3 keys x 3 actions x 3
  nonces (`test_hl_fast_sign_prototype_is_byte_identical`).
- Exact change: in `__init__`, precompute `domain_separator = keccak(EIP712Domain typehash ‖ keccak("Exchange") ‖ keccak("1") ‖
  uint256(1337) ‖ address(0))`, `AGENT_TYPEHASH = keccak("Agent(string source,bytes32 connectionId)")` and `keccak(source)`. Build one
  `coincurve.PrivateKey` (fall back to `eth_keys`) inside the `_NoCopy` holder. Per call: `digest = keccak(0x1901 ‖ domain_separator ‖
  keccak(AGENT_TYPEHASH ‖ source_hash ‖ action_hash))`, then `sign_recoverable(digest, hasher=None)` -> `{r: hex(r), s: hex(s),
  v: rec_id + 27}`. The action-type allowlist, builder refusal and testnet-source refusal stay exactly as they are.
- Effect on the HL path (estimate: current minus the measured signing saving): `e2e_submit_pooled_fake_conn` 372 µs -> about 110 µs.

### P4. EVM EIP-1559 signing with a direct RLP envelope

- Where: `EvmEip1559Signer.sign_transaction`, `apex/live/live_signers.py:956`. Line 960 calls
  `Account.sign_transaction(built, self._acct.key)`. Profile: 683 `isinstance` calls, 34 `eth_utils` decorator validations,
  `inspect._bind` and a pubkey re-derivation per sign.
- Prototype `proto_evm_fast_sign`: 670 -> 156 µs (full run), 375 -> 76 µs (fast run). Byte-identical raw tx and tx hash over
  3 keys x 2 chains x 3 txs (empty data, value > 0, access list, 2^40 nonce).
- Exact change: keep `build_transaction` (all validation and approval refusals). Then RLP-encode `[chainId, nonce, maxPriority,
  maxFee, gas, to, value, data, accessList]` with minimal big-endian ints. Sign `keccak(0x02 ‖ rlp(fields))` with the once-built key,
  and emit `0x02 ‖ rlp(fields + [y_parity, r, s])` with `tx_hash = keccak(raw)`. The `raw.startswith("0x02")` check stays.

### P5. Polymarket EIP-712 order signing

- Where: `PolymarketEip712Signer.sign_order`, `apex/live/live_signers.py:560` (`Account.sign_typed_data` at `:566`).
- Prototype `proto_poly_fast_sign`: 670 -> 220 µs (full run), 362 -> 109 µs (fast run). Same signature and order hash bytes for BUY,
  SELL and int side, neg-risk and not, over 3 keys. The order hash also equals `polymarket_order_hash`.
- Exact change: keep `polymarket_order_message` (validation). Precompute the Order type hash from `POLY_ORDER_TYPES` and both
  domain separators (CTF and neg-risk). Hash the struct as 32-byte words (uint big-endian, address left-padded) and sign with the
  once-built key. The remaining ~110 µs is `polymarket_order_message`'s checksum-address validation, a candidate for a later pass.

### P6. Secret scrubbing: cache `is_secret_key`, compile the secret pattern once

- Where: `is_secret_key` (`apex/live/deribit_mt5_pred_transports.py:300`) runs a regex `sub` plus a substring scan for every key of
  every answer (88 calls per MT5 roundtrip). `scrub` (`:305`) sorts, escapes and compiles the secret-value pattern on every call.
- Measured (scratch monkeypatch of an `lru_cache` on str keys into the module): MT5 roundtrip 721 -> 627 µs.
- Exact change: `@functools.lru_cache(maxsize=4096)` on a str-only inner function (non-str keys keep the current path), and cache the
  compiled secret pattern on the transport, rebuilt only when the secret set changes (token refresh).

### P7. `_is_link` as one `os.lstat`

- Where: `apex/live/deribit_mt5_pred_transports.py:390`. `Path.is_symlink()` plus `Path.is_junction()` are two lstat calls, and an MT5
  roundtrip does 9 of these (13 `stat` calls).
- Prototype `proto_is_link`: 29 -> 10 µs per check. Same answer for a file, a directory, a missing path and a symlink.
- Exact change: one `os.lstat(p)`. Then `S_ISLNK(st_mode) or st_reparse_tag == IO_REPARSE_TAG_MOUNT_POINT`, and False on `OSError`, as
  `is_symlink` / `is_junction` already return. The check still runs on every access (no caching: a swapped folder must still be
  refused).

### P8. `_has_ctl` as one compiled regex

- Where: `apex/live/deribit_mt5_pred_transports.py:186`, a per-character generator. Kalshi runs it on every header, including the
  344-character RSA signature (11 calls, profile 84 µs per send).
- Prototype `proto_has_ctl`: 26 -> 2 µs per header. Same answer over control, DEL, high and normal characters.
- Exact change: `_CTL_RE = re.compile(r"[\x00-\x1f\x7f]")` and `return _CTL_RE.search(s) is not None`.

### P9. `dumps_exact` exact-type fast path

- Where: `apex/live/deribit_mt5_pred_transports.py:214`. It is recursive, calls `json.dumps` for every string, and checks
  `isinstance(..., typing.Mapping)` at every node. MT5 calls it 112 times per roundtrip; Polymarket calls it about 2,000 times per send
  (because of P1).
- Prototype `proto_dumps_exact_fast`: 21.5 -> 6.5 µs on a Deribit order doc. Same text over 25 cases (Decimal exponent forms, unicode,
  control characters, str and int subclasses, refusals).
- Exact change: dispatch on `type(obj)` first. Use `json.encoder.encode_basestring_ascii` (the C function `json.dumps(str)` itself
  uses) for exact `str` keys and values. Fall back to the current function for anything else (Decimal, subclasses, refusals).

### P10. `_assert_json_safe` builds its error path only on failure

- Where: `apex/live/onchain_relay_transports.py:247`. Every element formats `f"{path}[{i}]"` / `f"{path}.{k}"` even when nothing is
  wrong (34-38 calls per bundle, profile 40-63 µs per Jito / Sui / EVM e2e).
- Exact change: walk with an exact-type fast path and pass the parent path plus key lazily (a tuple). Build the string only in the
  `raise`. Same codes and the same path text on failure. Not prototyped; the estimate comes from the profile share.

### P11. core_bridge per-call dispatch

- Where: `apex/core_bridge.py:250` `_contract_matches` (rebuilds the rules tuple from `globals()` on every call), `:263`
  `_speed_route`, `:570` `_amm_route`, `:2505` `_sk_route` (an `os.environ` read and attribute lookups per call).
- Measured: `hl_alo_dispatch.wrapper_native` 2.8 µs against `raw_native_call` 1.2 µs. For `jito_ev_lamports` (2.8 against 1.8 µs),
  `meme_shield_eval` (2.9 against 2.2 µs) and `cpmm_quote` (4.3 against 3.2 µs), the native route is slower than the Python twin.
- Exact change: cache `(core, os.environ.get(SWITCH), route)` per kernel and re-resolve only when the switch value or the module object
  changes (one dict lookup plus one env read). Keep the strict-mode and fallback-logging behavior exactly.
- Shipped (W61 A10, lane-b): every family's route (speed, Solana AMM, multi-chain AMM, fleet, stage) is resolved once into
  `_ROUTES`, keyed by the `_core` object and whether the switch is "0"; any write to a module attribute drops the cache, so a
  swapped core or a changed rule re-resolves. One env read per call; strict mode and fallback logging are unchanged. Native is
  still slower than the twin for `jito_ev`, `meme_shield` and `cpmm_quote` (PyO3 argument conversion costs more than the twin's
  arithmetic: 1.89 / 2.13 / 3.34 us native against 1.56 / 1.93 / 2.98 us twin, after the cache). `TWIN_FASTER` (twin by
  default for those three) ships EMPTY: it would make `hot_path_status()` report "python" for them and fail the readiness gates
  that require 13 native kernels (`apex/pre_account_readiness_verifier.py`, `apex/zero_cap_4chain_deployment_harness.py`).
  Follow-up PR: populate it together with those consumers. A generation counter keeps a resolve raced by a module write from
  caching a stale route. Bench p50 before -> after (route cache only, from the measured run): hl_alo 2.7 -> 2.0 us;
  `hl_alo_dispatch.wrapper_native` 2.5 -> 2.0 us (raw 0.6).
- Ops note (not code): this machine's `apex_core` build does not register the Wave 60 stage kernels (`sor_split`, `netting`,
  `dutch_kelly`, ...; `hot_path_status()["stage_kernels"]` says "this build does not register the kernel"), so they run as Python
  twins here. Rebuilding is the research job `rust_build` (`python -m apex.rust_build`), an owner-scheduled action.

### P12. HL msgpack `_pack` exact-type dispatch

- Where: `apex/live/live_signers.py:256`, 386 `isinstance` calls per HL order (stage `action_hash_msgpack_keccak` 11.7 µs).
- Exact change: dispatch on `type(o) is dict / str / int / bool / list` before the generic chain. The byte output is pinned by the
  existing msgpack vectors in `tests/test_wave60_b1_live_signers_and_pooled_http.py`. Estimate ~6 µs; not prototyped.

### P13. Binance query encoding

- Where: `apex/live/cex_signed_transports.py:215` `binance_signed_query`. `urlencode` runs `quote_plus` on each of ~10 parameters
  (stage `hmac_sign_query` 9.4 µs).
- Exact change: a precompiled `[A-Za-z0-9._~-]*` fast path that skips quoting for parameters that need none (symbols, sides, decimal
  strings, cloids) and falls back to `quote_plus` otherwise. Same bytes, so the same signature. Estimate ~4 µs; not prototyped.

### P14. Inherent costs (no proposal)

- Kalshi RSA-PSS 2048 signing (`apex/live/live_signers.py:661`): 398 µs p50 is the OpenSSL private-key operation itself. The venue
  requires RSA-PSS, so the only lever is to keep signing off paths that do not need it.
- Coinbase ES256 JWT (`apex/live/cex_signed_transports.py:1220`): 61 µs, of which the P-256 signature is most. The header and claims
  change every second, so there is little to precompute.
- TLS record I/O on the keep-alive pool: about 100 µs of `_ssl` read/write per request on loopback, inherent to TLS.

## Lane A changes shipped in this PR (for reference)

`apex/signal_envelope_bridge.py` and `apex/fund/benchmark_certifier.py` (the signal -> envelope stage, A/B against an untouched HEAD
worktree, n=600):

| stage | before p50 | after p50 |
|---|---:|---:|
| stage2_hl_uncertified | 63.6 µs | 50.2 µs |
| stage2_hl_certified | 113.0 µs | 77.8 µs |
| stage3_cex_certified | 169.7 µs | 117.8 µs |
| verify_certificate | 36.7 µs | 18.5 µs |
| e2e stage2 + stage3 | 288.4 µs | 200.6 µs |

The changes:
- exact-type fast paths in `_walk` and `_sanitize_json`
- the idempotent second sanitize is skipped in `compute_certificate_fingerprint`
- an `lru_cache` on the certificate timestamp parse
- the testnet scan key set is built once instead of once per key

Output identity: the same corpus hash over all 17 valid envelopes plus refusal candidates before and after. The test suite also holds
the original functions verbatim and compares them on an adversarial corpus and on every Stage 1-7 envelope.
