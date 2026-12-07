# Pending spec: direct Geyser ingest for sol_jito_bot (W68 follow-up)

Status: proposal only. Nothing here is built. It arms nothing and changes no venue rule.

## Where things stand after W68 (`w68/push-triggers-default`)

- `sol_jito_bot` has no Geyser, LaserStream or Yellowstone client of its own. Each cycle reads one
  single-slot RPC snapshot (`getMultipleAccounts` + `getSlot`) through the read-only allowlist.
- `deploy/solana_laserstream_relay.mjs` is the only streaming client. It subscribes to Helius
  LaserStream or Triton Yellowstone, decodes account updates, and republishes them on a loopback
  NDJSON event bus. The bus has these topics: `sol_delta` (account changes), `heartbeat` (slot),
  `meme_frame` and `logs`. Every event carries a contiguous `seq`.
- W68 wires that bus in as the default trigger when `SOL_JITO_EVENT_BUS_PORT` or
  `SOL_JITO_EVENT_BUS_SOCKET` is set:
  - a changed `sol_delta` starts a cycle;
  - a `heartbeat` only proves the bus is live;
  - every cycle takes its own single-slot RPC snapshot (the bus event is a wake-up only, so the
    trigger keeps no `seq` bookkeeping that a relay restart could wedge);
  - if the bus is silent for 2 s, or its socket closes, the 1,000 ms poll takes over and
    `keeper_status.json.soakMetrics.pushTrigger.healthy` reads `false`.
- What remains is two hops: Geyser → relay → loopback → bot. The cycle also re-reads over RPC the
  accounts the stream already delivered.

## Proposal

1. **Snapshot from the stream, not RPC.** The relay already keeps a slot-consistent cache
   (`getSolJitoSnapshot`, `checkSlotLiveness`). Add a `snapshot` request on the bus: the client sends
   `{"op":"snapshot","addresses":[...]}` and the relay answers with one consistent slot. The bot then
   skips the RPC `getMultipleAccounts` while the relay reports `SLOT_LIVE`. If the reply is stale, its
   slots are skewed, or it is missing, the bot falls back to the current RPC path. The existing
   slot-freshness checks still apply: `checkSlotFreshness` and `SOL_JITO_OPPORTUNITY_MAX_AGE_MS`.
2. **Replay on reconnect.** The relay's ring buffer already has `readSince(seq)`, but only inside its
   own process. Expose it on the socket as `{"op":"since","seq":N}` so that after a short disconnect the
   client replays the events it missed. Today a reconnect forces a full re-read instead. The same
   change serves `meme_jito_bot` once its bus push lands (spec: `docs/pending/meme_bus_default.md`).
   It would also fix the bus `seq` resetting when the relay restarts. Include a relay session id
   (`epoch`) in every event so a consumer can tell a restart from a gap.
3. **Direct in-process Geyser (optional, after 1 and 2 are measured).** Only build this if the loopback
   hop costs too much once measured. Target: p95 > 1 ms of the detection-to-cycle-start budget with
   `keepers_evm/bench/push_vs_poll_latency.mjs`-style instrumentation on the EU host. If so, embed the
   relay's transport in the bot process behind the same `createSolPushTrigger` gate, keeping the
   read-only allowlist. The extra subscription must be weighed against provider connection limits.

## Invariants any implementation keeps

- Loopback or unix socket only. No credentials travel on the bus. Provider keys stay in the relay's env.
- Candidates are never admitted from data older than the current snapshot slot or opportunity-age gates.
- A gap or a reconnect never quietly carries on as if contiguous. It either replays (step 2) or forces a
  full re-read.
- If the stream goes stale, the bot falls back to polling and reports unhealthy. It never stalls.
- Nothing here signs, sends or arms anything.

## Tests to require

- A gap, a duplicate and a relay epoch change, each replayed through a loopback mock relay.
- A snapshot reply that is stale or has skewed slots falls back to RPC.
- Replay after a short disconnect delivers exactly the missed sequence numbers.
- Latency of the bus snapshot path vs the RPC path, measured with the W68 benchmark harness.
