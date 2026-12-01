# Meme Jito shadow runner

Run with Node 22. The package uses Node built-ins. Work from the repo root for the commands below.

~~~powershell
$env:MEME_JITO_LIVE_ARMED = '0'
node --test meme_jito_bot/test/unit/meme_jito.test.mjs
node meme_jito_bot/meme_jito_runner.mjs --sample
node meme_jito_bot/meme_jito_runner.mjs --once
node meme_jito_bot/meme_jito_runner.mjs --poll-ms 25
~~~

Use `--state-dir PATH` to choose a dedicated state directory. The default is `state/paper/meme_jito_bot` under the repo root. The sample replays fixed frames offline and writes `keeper_status.sample.json`. A normal poll tails decoded frames in `feed.jsonl` or `MEME_JITO_FEED_PATH`. `--once` drains one bounded batch. Normal mode drains batches serially. Optional RPC and Jito tip-floor probes run at startup and report health in the first status. A value other than the string `0` for `MEME_JITO_LIVE_ARMED` exits with code 2. An unset value defaults to `0`.

## Decoded feed contract

Use a local, read-only decoding relay for Helius LaserStream or Triton Yellowstone. The relay owns the protobuf subscription, program decoding, fork filtering, source/receipt clocking, and enrichment. It writes newline-terminated JSON, in nondecreasing decision time, with a strictly increasing watermark per market. Keep the input append-only for the lifetime of the state directory. Use a fresh state directory for an independent replay. The runner verifies the feed identity and the last committed frame on restart.

- A frame contains `launch`, `decision`, `events` and `complete`. The launch includes `asset`, `deployer`, `chain`, `venue`, `supply`, `earlierSuccess`, `socialsPresent` and `metadataBps`. Set `complete` only when the relay has the as-of cache and authority observations needed for a decision.
- Observations use `{ kind, ref, at, seen? }`. A stamp is `{ slot, ms, index }` using native chain slots or blocks and UTC epoch milliseconds. For decoded Solana transactions, the relay can wrap an observation in `{ provider, update, receivedAtMs, receivedIndex?, event }`. The normalizer accepts `yellowstone`, `helius-laserstream` and `relay`. For wrappers, `update.transaction.slot` supplies the slot and nested transaction metadata can supply the fallback signature and index. For Base and BSC use relay frames with canonical asset and wallet identities. The relay maps cross-chain reputation identities when there is evidence for the link.
- The Shield cache accepts `authority` (`mintLive`, `freezeLive`, `lpLocked`), `history` (`deployer`), `funding` (`sender`, `recipient`), `buy` (`buyer`, `quantity`, optional `bundle`, `ownFill`, `sniper`), `sell` (`seller`, `quantity`), `transfer` (`sender`, `recipient`, `quantity`), `holders` (`balances` and optional `excluded`), `liquidity` (`fdvLamports`, `realLamports`) and `social` (`signal`). Publish the relevant causal prefix on each tick. Include factory seeds and their optional `seedEvidence` watermark.
- Optional `quote` carries `askLamports`, `bidLamports`, `priceUnits`, `lotUnits`, `askDepthUnits`, `bidDepthUnits`, `feeBps`, `networkFeeLamports` and `tipLamports` for the frame's market. Prices are lamports per `priceUnits` base units. The matcher uses the ask on entries and the bid on reductions, with explicit depth and fees. Use zero tip and SOL-equivalent prices from executable quotes for cross-chain shadow comparisons. Continue supplying market frames for open positions so exit timers and pending reductions can advance.
- Supply all money, fees, bps and base-unit amounts as decimal strings. Additional stamped observations and field examples are in the unit fixtures. `factoryLatency` supplies measured `exitsMs` and `dumpsMs`, `followTrades` supplies net P&L at `followDelayMs`, and `tipFloor` carries sampled `lamports`. M8 consumes timestamped official announcements with a scheduled opening. H14 consumes a completed swap and matched executable legs, then logs the fee-adjusted opportunity. H1/H2 log forensic signals and H1 can veto new entries or trigger a shadow reduction.

`sampleFrames()` in `meme_jito_runner.mjs` is an executable four-frame feed example with a later quote for entry, a half exit at 2×, and a developer-sale exit.

## EU or New York VPS runbook

1. Place the decoding relay and Node 22 runner on the same VPS in Frankfurt, Amsterdam, or New York. Synchronize clocks, pin the provider region, and run the offline sample before pointing the runner at a feed. Keep subscription credentials in the relay's secret store. Solana RPC is allowlisted and the Jito tip-floor request is a public GET. Provider references are the [Yellowstone protobuf contract](https://github.com/rpcpool/yellowstone-grpc/blob/master/yellowstone-grpc-proto/proto/geyser.proto), [Solana simulation reference](https://solana.com/docs/rpc/http/simulatetransaction), and [Jito tip-floor and atomic bundle documentation](https://docs.jito.wtf/lowlatencytxnsend/).
2. For the 3–5 day shadow window after trial registration, inspect `keeper_status.json`, append-only `tape.jsonl`, and rotating `events.jsonl`. Compare `decisionMs` (local normalization and strategy planning) with `createToDecisionFeedMs` (relay source-to-decision time). Check the 50 ms target on the VPS, landed-depth assumptions, fees and tips, M2 exit/dump medians, and net results per module. The sample only exercises fixture timing.
3. Create `HALT` in the state directory to block new entries while the book continues to process reductions. UTC daily and trailing 24-hour realized loss gates also cover outstanding risk reserves. Five consecutive closed losses latch the book across restarts. Keep the checkpoint, feed and tape together. After an unclean process exit, verify the writer is gone before removing its stale `runner.lock`. A corrupt or missing checkpoint alongside prior output stops the runner.
4. Hand the shadow tape and per-module evidence to the owner for the micro-live decision. The planned pilot is seven days at minimum size with a hard loss cap and a separate capped wallet. Micro-live requires owner approval and a separate, reviewed Lane B execution adapter. This build only exposes shadow actions and read-only probes.

## Low-latency bus mode (shadow only)

`node meme_jito_runner.mjs --bus-port N` (or `--bus-socket PATH`) connects to the relay's loopback event bus
(`deploy/solana_laserstream_relay.mjs --event-bus-port N`) and decides each frame in memory as it arrives, with no
`feed.jsonl` polling. Decided records are journaled in batches (`--flush-ms`, default 250; `--batch`, default 64) through the
same crash-safe checkpoint protocol as the file runner, in a separate state directory (`state/paper/meme_jito_bot/bus/`).
After a crash at most one unflushed batch is lost; the session resumes after the last journaled bus sequence and skips
re-delivered frames.

The fast shield now treats an authority read that failed (`rpcError`, `checkFailed`, or an error / timeout status) as a
risk that blocks entries, and the H1/H2 gate verifies authority when the caller passes one. With an upstream screener
snapshot (`shieldSnapshot`) the instant Meme Shield bitmask runs too, natively when `rust/apex-napi` is built, otherwise as
the exact JS twin. `MEME_JITO_LIVE_ARMED` must stay `0`; any other value exits 2 before any I/O.
