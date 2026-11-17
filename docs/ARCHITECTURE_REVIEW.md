# Architecture review: speed, languages, refactors (2026-11-17)

Asked by the owner: should anything be refactored or moved to a faster language such as Rust, above all for the arbitrage, to be "the fastest globally, zero lag"; add only where it earns more or keeps the system up. This is a review and a plan. Nothing in the trading path was changed for it; one read-only probe was added (`/api/latency`).

## Verdict

1. **No Rust rewrite.** The code is not where the time goes. One order takes about 2,100 ms; the Python in it is a few milliseconds. A rewrite would save under 1 % of that and put real money on 29,000 lines of new, unproven code in place of code with 1,997 tests.
2. **"Fastest globally" is not a race this system is in, and it should stay out of it.** Hyperliquid's validators are in AWS Tokyo; the firms that compete on speed sit there with their own nodes. This PC is in Bali, 126 ms from the exchange per round trip. More to the point, no strategy here earns by being first: the stack decides on 4-hour and daily bars, and the one arbitrage that looks promising decides every 5 minutes and scored the same when every decision was made 5 minutes late.
3. **What does pay, in order:** (a) run the live loops on a small server in Tokyo, for uptime first and latency second; (b) remove the wasted round trips in the order path, in Python; (c) stops that work with the PC off; (d) for the arbitrage, both legs in one action, and a dedicated executor only once its forward test passes.

## What was measured (2026-11-17, from this PC)

| What | Result | Source |
|---|---|---|
| TCP connect to Hyperliquid's edge (CloudFront, Jakarta) | 35 ms | `/api/latency` |
| One read on a kept-alive connection (Bali to Jakarta edge to Tokyo and back) | 126 ms median (113 to 226) | `/api/latency` |
| One read on a new connection, which is how most of the code calls | 222 ms median | `/api/latency` |
| Time between consecutive real orders in the testnet copy | 2.1 s median, 3.1 s at the 90th percentile (209 orders) | `testnet_fills.jsonl` |
| A whole testnet pass | 60 to 190 s; about 55 s before the first order, whatever the order count | `journal.jsonl` |
| Twin arbitrage, decisions on time against 5 minutes late | Sharpe 15.06 against 15.90 (`twin_tape`), 9.89 against 10.36 (`twin_tight`); 8 to 20 trades, 11 days | HL_EDGE section 75 |
| Resting (maker) orders against taking | No policy beat taking; passive fills moved 5 to 10 bp against us within 15 minutes | reports/maker_exec_251 |
| Turnover cost | about 413 times equity a year traded, about 31 % of equity a year in execution at 7.5 bp | reports/maker_exec_251 |
| This PC as a host | asleep 142 of 336 hours, 7 unexpected shutdowns in 14 days | deploy/README.md |

Outside measurements: Hyperliquid's validators are all in AWS ap-northeast-1 (Tokyo); a market order sent from inside that region took a median 884 ms from send to fill confirmation, 5 ms of it network (Glassnode, March 2026); Hyperliquid's own documentation gives 0.2 s median for a co-located client. So the exchange itself, not the client, sets the floor at a few hundred milliseconds.

## Where one order's 2.1 seconds go

Sequential round trips, each on a new connection: two reads for the account's margin, one for the order book, the order itself (which the exchange takes several hundred milliseconds to confirm), and usually one more read for the fee. That is three to four reads at 222 ms plus the order, with file writes between them. The code between the round trips is arithmetic on a handful of numbers.

On mainnet the same pattern is heavier: `MainnetVenue.submit` reads the whole account (five reads) before every opening order, and each pass builds a new exchange object and reloads about 850 markets. At the measured 222 ms a read, the first pass of 70 orders would take about two minutes, and the last order would be priced from a mid read two minutes earlier. An immediate-or-cancel order priced 0.5 % from a stale mid misses when the market has moved, and a missed order is a failed order.

## The map

### A. Hosting: a Tokyo server for the live loops (largest gain)

- **Why:** uptime. The PC sleeps, blue-screens, loses power and internet, and today a foreground window blocked a restart for 17 minutes. A real-money book with stops that run only in a window on this PC is the largest open risk in the system (HL_EDGE section 78).
- **Latency as a by-product:** about 126 ms a read becomes about 5 ms. A 70-order pass goes from minutes to seconds.
- **What exists:** `deploy/` already runs the recorder, the hourly tick and the watch in Docker with restart policies, for paper and testnet. It has no mainnet path, by design.
- **What it needs:** the mainnet loop as a sixth service; the API wallet's key on the server (an agent key can trade and cannot withdraw, and the server should hold nothing else); the app reading the server's state (or the app served from there over Tailscale). 2 CPUs and 4 GB are enough.
- **Owner's decision:** renting the server and placing the key there.

### B. The order path, in Python (cheap, measurable)

1. **One kept-alive connection for every read.** `apex/http_keepalive.py` already exists and the hourly ticks use it; the live venues still call `requests.post`. 222 ms a read becomes 126 ms here, 5 ms in Tokyo.
2. **Read the account once a pass, not once an order.** Keep the margin check, fed from a reading no older than a few seconds. About 1.1 s an order saved on mainnet.
3. **A fresh mid for each order** (one `allMids` every few seconds), so no order is priced from a minutes-old mid.
4. **Build the exchange object once per process**, not once a pass.
5. **Send a pass's orders in one action.** Hyperliquid takes many orders in one signed action; they land in the same block. Needs care with the order gate and the per-order margin check, so it comes last and on the testnet first.

These touch the real-money path. Each goes in with tests, on the testnet first, and on mainnet only with the owner's go.

### C. Stops that do not depend on this machine

- Protective stop orders resting on the exchange (proposed earlier; changes what the signer may send, so the owner's decision).
- A WebSocket feed for the watch, so a stop is acted on in seconds instead of at the next 5-minute look. Python's `websockets` is already a dependency and the recorder already uses it.
- An alert when an armed loop goes quiet.

### D. The arbitrage

- **What it is:** one asset listed twice (SKHX/SKHY, KR200/EWY, JP225/EWJ on the builder exchange). Gaps of 0.3 to 1 % that close over hours to days. Eleven days and 8 to 20 trades so far; on forward test until 12 weeks.
- **What speed means for it:** not being first, but getting both legs at once. Today each leg would be sent seconds apart. Both legs in one action (B5) removes that.
- **What it needs before any speed work:** its forward verdict, and the isolated-margin measurement (EWY and EWJ are isolated-only).
- **If it passes:** a small event-driven executor on the WebSocket feed, in Python, on the Tokyo server. With the network at 5 ms and the exchange at 200 to 900 ms, Python's few milliseconds are still not the constraint. Rust is worth revisiting only if a later measurement shows our own code as the largest part of the delay, which needs a strategy that competes at the tens-of-milliseconds level. None here does, and the maker test says we would be the slow side of that trade.

### E. Where compiled speed does help: research

Backtests and tape replays are CPU work. `numba` is already a dependency. Faster replays mean more ideas tested per day, which is where new edge comes from. This is optional and touches no live code.

### F. Structure (no language change)

- **Three venue classes repeat the send-and-confirm logic** (`HyperliquidTestnetVenue`, `StackTestnetVenue`, `MainnetVenue`), and only the testnet copy reads the book first. One shared function with the same tests would stop the two paths drifting apart. After the pilot's first week, not before.
- **Sixty call sites reach the exchange directly** (`requests.post`, `urlopen`). One client would give keep-alive, timing and retries everywhere, and a latency record for free.
- **`app.js` (1,967 lines) and `trading.py` (1,220)** are large but work; split them when next changed, not for its own sake.
- **State in JSON files under a lock** is right at this size. A database would add a moving part and no profit.

## What not to do

- Rewrite working, tested trading code in another language.
- Chase maker rebates or queue position: measured, it loses to adverse selection here.
- Run a Hyperliquid node (about $3,500 a month by one provider's estimate) for strategies that decide every 5 minutes or slower.
- Add turnover. Execution cost is about 31 % of equity a year at the current turnover; trading less is worth more than trading faster.

## Order of work

1. Owner decides on the Tokyo server (A) and on exchange-side stops (C).
2. B1 to B4 on the testnet path, measured before and after with `/api/latency` and the per-order timings.
3. The same on the mainnet path, after the first armed week.
4. B5 and the arbitrage executor when the twin rules have their forward verdict.
