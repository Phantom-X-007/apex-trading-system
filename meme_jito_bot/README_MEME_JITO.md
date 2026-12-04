# Meme Jito runner (shadow by default, live when armed)

Run with Node 22. The package uses Node built-ins. Work from the repo root for the commands below.

## Wave 58 PR-B9 — armed live execution (Lane B, `MEME_JITO_LIVE_ARMED=0` by default)

`MEME_JITO_LIVE_ARMED` unset or `0` keeps everything below unchanged: shadow decisions only, no key read, nothing signed or sent. `1` arms live execution through `meme_live_executor.mjs`; any other value exits 2 before I/O, and `--sample` exits 2 when armed. The decision code (M1, M2, M3, M4, M7, M8, M9, H1/H2 shields, H14, breakers) is untouched: armed, it still runs with a keyless, disarmed environment, and every journaled `entry_intent`, M2 factory snipes included, becomes one live buy while exit triggers become live sells.

- **Preflight (exit 2 on any refusal):** https `MEME_JITO_RPC_URLS`, a Jito Block Engine (`MEME_JITO_BLOCK_ENGINE_REGIONS` or `MEME_JITO_BLOCK_ENGINE_URLS`), a https Jupiter v6 swap API (`MEME_JITO_SWAP_API_URL`), the Ed25519 key (`MEME_JITO_PRIVATE_KEY_FILE` or `MEME_JITO_PRIVATE_KEY`: this bot's own wallet; `sol_jito_bot`'s `APEX_SOL_*` key is refused (W62 B2); a key file is never a symlink and on POSIX is owned by the service user with mode 0600, a rule skipped on Windows), the signer lock `state/paper/.signer_lock_sol_<pubkey>.lock`, no `GLOBAL_HALT` / `HALT`, mainnet genesis, a fresh SOL balance at or above `MEME_JITO_MIN_SOL_BALANCE_LAMPORTS` (0.5 SOL), a fresh blockhash and verified tip accounts.
- **Each order** is one single-signer atomic v0 transaction `[CU limit, CU price, swap setup, swap, cleanup, Jito tip]` in a one-transaction Jito bundle: the signer refuses Drift anywhere (Hard Line 5), allows only the payer's own ATA creation, SOL wrap and WSOL close around the swap, and pays the tip last. `simulateTransaction` (`sigVerify: true`) must pass with the guard: a buy spends at most stake + tip + fee + rent allowance and receives at least the quote's minimum out; a sell sells at most the planned units and nets at least minimum out - tip - fee. The signed transaction is journaled (fsync + rename) before `sendBundle`; nothing is ever resent, and a re-decided frame after a crash is recognised by its intent key.
- **Tips stay competitive:** the landed P50 tip floor x 1.15 (`calibrateTip`, the shadow formula), capped by `MEME_JITO_MAX_TIP_LAMPORTS` (`DEFAULT_MAX_TIP_LAMPORTS`, 0.02 SOL). With no live floor known, buys tip `calibrateTip(STATIC_TIP_FLOOR_P50_LAMPORTS)` = 11,500 lamports, while reduce-only exits tip the cap so they land in congestion (re-sent once at the static tip if the wallet cannot afford the cap).
- **Buy-side mint checks:** the mint is read from chain before every buy; a set `freeze_authority` (SPL Token or Token-2022, `MINT_FREEZE_AUTHORITY_SET`), malformed mint data, or a Token-2022 extension that can claw back, block, freeze, hook or tax the position refuses the buy. Sells never run these checks.
- **Positions** live in `live_positions.json` (`PENDING_ENTRY -> OPEN -> PENDING_EXIT -> CLOSED`, or `ENTRY_ABANDONED`). Exits follow the shadow book's `exit_fill` / `pendingExit` triggers plus a per-strategy maximum hold (M2 2 s, M1/M3/M7/M8/M9 10 min, M4 30 min). `HALT` / `GLOBAL_HALT` block entries; exits are reduce-only and keep running. Only Solana markets go live; Base / BSC signals stay shadow (`LIVE_CHAIN_UNSUPPORTED`).
- **Status:** armed `keeper_status.json` has `mode: "live_armed"` (`bus_live_armed` on the bus), `liveArmed`, `liveOrderCapable`, a `live` block and, at the top level, `gas_balance_base_units` + `gasObservedAtMs` while the balance read is at most 30 s old. `deploy/fleet_supervisor.mjs` lists this bot with `statusFile: null`, so its gas watchdog does not read this file yet (see the PR follow-ups).

~~~powershell
$env:MEME_JITO_LIVE_ARMED = '0'
node --test meme_jito_bot/test/unit/meme_jito.test.mjs
node meme_jito_bot/meme_jito_runner.mjs --sample
node meme_jito_bot/meme_jito_runner.mjs --once
node meme_jito_bot/meme_jito_runner.mjs --poll-ms 25
~~~

Use `--state-dir PATH` to choose a dedicated state directory. The default is `state/paper/meme_jito_bot` under the repo root. The sample replays fixed frames offline and writes `keeper_status.sample.json`. A normal poll tails decoded frames in `feed.jsonl` or `MEME_JITO_FEED_PATH`. `--once` drains one bounded batch. Normal mode drains batches serially. Optional RPC and Jito tip-floor probes run at startup and report health in the first status. An unset `MEME_JITO_LIVE_ARMED` defaults to `0`; `1` arms live execution (above) and any other value exits with code 2.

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
4. Hand the shadow tape and per-module evidence to the owner for the micro-live decision. The planned pilot is seven days at minimum size with a hard loss cap and a separate capped wallet. Micro-live requires owner approval; the Lane B execution adapter is `meme_live_executor.mjs` (Wave 58 PR-B9) and stays disarmed until the owner sets `MEME_JITO_LIVE_ARMED=1`.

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
the exact JS twin. Armed bus mode executes each decided record at once (before its batch flush; the live journal keeps a re-decided frame from being sent twice) and ticks the live positions every 500 ms.
