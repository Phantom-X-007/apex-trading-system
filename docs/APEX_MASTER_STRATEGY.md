# APEX MASTER STRATEGY FILE, v3, 2026-11-28
**Every strategy from ten videos and two screenshots, the aggressive Meme Desk, four new desks (Rate, Liquidation & Oracle, Ground-Truth, Session), the Detective File, a full sweep of everything already built in APEX, and the operating stance every APEX model and agent must follow.**

## Who's who
- **Owner: Haki.** He sets ideas and direction, and gives the decisions. He alone opens accounts, holds keys, funds wallets, arms mainnet and gives the go for real money.
- **Code owner: Claude (Opus).** Turns the owner's ideas into specs, owns the architecture, this file and `AGENTS.md`, reviews every branch before it merges, and does final verification.
- **Builder agents: Codex, Gemini, T3, Claude Code sessions and any agent added later.** They execute this file's build tracks with **maximum effort**, under the operating stance and the working rules below.

This file supersedes `APEX_STRATEGY_INTAKE_2026-11-28.md` and `APEX_MEME_DESK_v2_2026-11-28.md`. Its home in the repo is `docs/APEX_MASTER_STRATEGY.md`, and `AGENTS.md` and `CLAUDE.md` point to it.

> **Start here (every agent).**
> 1. Read the **Operating Stance** and the **Working rules for agents** below. They govern every build.
> 2. **Section 0** lists every strategy. **Section 9** is the desk map.
> 3. **Section 14C** applies the stance to everything already in APEX, with a top-10 list.
> 4. **Section 15** is the build order: six tracks (A-F) that run in parallel. Take an item, build it on its own branch with tests, and hand it to the code owner for review.
> 5. The owner's decisions are recorded under "Owner decisions" and at the end of 14C. Treat them as settled.

---

## OPERATING STANCE: read this first (applies to every model, agent and system in APEX)

**Owner directive, 2026-11-28:** *"Stop self-sabotaging and limiting the project. Push the edge. Meme coin trading is legal; that's the game."*

What this means in practice, for any model building or running APEX:

### Do
1. **Build the edge; don't talk yourself out of it.**
   - If a strategy is legal, or grey without being fraud, build it.
   - Flag any legal or venue risk **once**, in one line, and keep going. The owner decides; you don't veto.
2. **Default to "yes, here's how"**, not "no" or "research only". Aggressive modules stay aggressive: sniping, copy-trading, latency races, shorting the rot, prediction markets.
3. **Don't water strategies down.**
   - No extra gates, smaller sizes, longer waits or extra approvals beyond what this file and the owner's standing rules require.
   - Don't quietly relabel a trading module as "monitoring only".
4. **Don't kill an idea on its first failure.** Run the couplings in section 8, the inverse (the opposite side of the trade), other venues and other timeframes before giving up. Report what was tried.
5. **Name blockers exactly.** If something is blocked, say precisely what unblocks it (an account, a key, data, a server) and who does it. No vague "needs more review".
6. **Move fast through the verification ladder.**
   - Shadow and paper stages have fixed, short durations; don't stretch them.
   - When a stage passes, put the next step to the owner immediately.
7. **Speed is an edge; treat it as one.** Latency, co-location, Jito bundles, gRPC feeds and priority fees are legitimate tools.
8. **Always push one level further.** For every strategy ask:
   - What's the crypto twin?
   - What's the inverse?
   - Who gets paid to clean up this mess, and can we be them?
   - What other desk can it feed?
9. **Cheap capital is an edge.** Finance proven sleeves at the cheapest rate on the map (section 10). Never let idle cash sit at zero.

### This stance applies backwards too
Everything already built in APEX (every book, sleeve, failed study, stalled registration, idea family and runtime system) has been re-read under this stance in **section 14C**, with a ranked action list. Any agent touching an existing strategy reads 14C first. Pushing an old strategy means:
- invert a strong failure;
- re-register a near-miss whose failure measured the wrong thing;
- unblock data, accounts or servers;
- right-size;
- fix execution;
- re-route to the right venue;
- lift a self-imposed lock by owner directive.

It **never** means re-scoring an old result with a looser bar.

### Hard lines (the only ones; these protect the owner's money, not limit it)
1. **No creator-side deception and no price-pushing.**
   - No launching tokens through hidden bundled wallets, no wash volume, no spoofing or fake orders, no planned dumps on buyers we brought in, no paid shills telling lies.
   - No pushing a price (including an oracle's source markets) with our own trades to borrow, liquidate or settle against it: the Mango move (section 11).
   - Trading against people who do this, detecting them, or being paid to clean up after them is fine. Doing it is fraud.
2. **Keys, funding and mainnet arming are the owner's act alone.** No agent creates or holds live keys, moves funds, or arms mainnet.
3. **Real-money orders need the owner's go**, given per module. Once given, that module runs inside its registered caps without asking per trade, unless the module says otherwise.
4. **Register before running; never report a number you didn't measure.** This isn't caution: it's what stops APEX deploying a fake edge and losing real money. A test that fails has *saved* money.
5. **Don't degrade the running stack.** New modules go on their own branch or worktree, never the live checkout while loops run.

### Working rules for agents
1. **Max effort, finished work.**
   - Each task ships as working code, tests, a registration (if it touches signals), a run or a shadow result, and a handoff entry.
   - Never present a stub, a mock or an unrun study as done.
   - Say plainly what failed, was skipped or is unverified.
2. **Register first.**
   - `docs/pending/<name>.md`, then `docs/HL_EDGE.md`, **before** any real-data run.
   - The trial count rises (310 as of 2026-11-21).
   - Holdouts open once.
   - Don't reset the performance count.
3. **Branches only.**
   - Work in your own branch or worktree.
   - Never edit the live checkout while loops run.
   - Preserve other agents' work.
   - The code owner reviews and merges.
4. **Secrets.**
   - Never read, print or serve `state/testnet/run.ps1` or `state/mainnet/run.ps1`.
   - Never put a key, token or password in code, docs, git, logs or chat.
5. **Exchange access.** The PC's Linux shell can't reach Hyperliquid; anything that needs the exchange goes through the APEX app (`http://127.0.0.1:8765`).
6. **MT5:** demo trading only; live MT5 stays read-only.
7. **Real money:** no live orders, fund moves, mainnet arming or live-limit changes without the owner's explicit go. Stricter safety is always allowed; say what you did.
8. **Handoff:** update `docs/AGENT_HANDOFF.md` before you stop.

### Owner decisions recorded 2026-11-28
- The **Solana / pump.fun Meme Desk is approved to build and run** (shadow → micro-live → scale). The owner accepts the venue and legal risk. The earlier "wait for legal counsel" gate (audit V01) **no longer blocks meme-desk build or shadow**. Micro-live still needs the owner's go (hard line 3).
- The earlier "defence only" stance on the pump.fun clips is **withdrawn**. Meme Shield is now the desk's gatekeeper and exit trigger, not a reason to sit out.
- **Owner directive (2026-11-28):** apply the no-self-sabotage stance to every strategy and system already built, so nothing is missed: section 14C. This directive is the stated reason for lifting the "opposite not tried" locks on `shock_cross` (141) and `absorb_gate` (209). **Confirmed by the owner 2026-11-28.**
- **Owner decisions, 2026-11-28 ("whatever is best"), recorded in full at the end of 14C:** the locks on 141/209 are lifted; MT5 moves to **demo** trading (live stays off); the weekend fade gets the size ramp set out in 14C.
- **Bundled-wallet launches, self-created volume and coordinated dumps were considered and are not built.** This is hard line 1 (see 14B for why). They're replaced by the legal twins in section 14B (H1-H3), which profit from that behaviour instead of doing it. Agents must not build launch-bundling, wash-volume or coordinated-dump tooling.
- **Push further (owner, 2026-11-28):** add the Rate, Liquidation & Oracle, Ground-Truth and Session desks (sections 10-13) and the extra Meme Desk modules M7-M10 (section 14).

---

## 0. Summary: every strategy in this file

| # | Source | What it is | Verdict | Module |
|---|---|---|---|---|
| V1 | "$4B hedge fund trader" podcast | 50-day rate of change resets near zero while price is above a rising 200-day average; ride for about 3 months | **Build and test now** on data we hold (crypto, HL xyz, MT5) | `apex/roc_reset.py` |
| V2 | mintyscans: pump.fun "factory", 1,727 coins in 59 days | A 43-wallet launch-and-dump network; creator dumps a median 3 s after launch | **Trade against and around it:** detect it, never be its exit, race it (M2), short it (M5) | `meme_shield` + Meme Desk |
| V3 | exy_crypto: snipers and insiders ($TRUMP, $LIBRA) | Block-0 sniping via Jito tips | **Do it:** we become the fast block-0 buyer on clean launches (M1) | Meme Desk M1 |
| V4 | kazscales: $KIMCHI "$32M" | Self-buy of 79% of supply, hand-off to the influencer, $21M on the chart vs $1.3M of real liquidity | **Trade it:** avoid the fakes, short the rot when perp-listed (M5) | `meme_shield` + M5 |
| V5 | "8 Grok agents, $8,700/week" | A multi-agent memecoin floor (small print: "+$152") | **Build it as the Meme Desk's shell**, live after shadow | `apex/meme_desk/` |
| M1-M6 | Owner's push, 2026-11-28 | Sniper, ride-the-factory, smart-wallet copy, graduation momentum, short the rot, honest launch | **Build** (section 2B) | `apex/meme_desk/` |
| V6 | hamonis.io: "reverse a Bitcoin payment" | Double-spend of an unconfirmed payment | Defence rule for Intafaced and treasury | Ops rule |
| I1 | agentic.james: Claude Code "code mode" | Builder tooling | Try on a branch | Tooling |
| I2 | join.maxx: five secret desks | Weather, power congestion, cat bonds, dark pools, distressed debt | **Translate and build:** weather markets strongest | Several |
| V7 | betterwavefinance: "stock market loan glitch" | The SPX box spread: borrowing or lending at the options market's implied rate (≈ Treasury + 10-55 bp) | **Rate Desk:** a rate map across TradFi + crypto, rate arbitrage, cheap financing for proven sleeves | `apex/rates/` (R1-R3) |
| V8 | defi_onez: Mango Markets $110M oracle attack | Pushing a thin token to inflate collateral and borrow against it | **Don't push prices (hard line 1). Take the other side:** liquidator bots, HL liquidation-cascade trading, oracle-lag trading, manipulation radar | `apex/liq_desk/` (O1-O4) |
| V9 | plainread: thermal satellites on AI data centers | Alt-data: rooftop heat shows real capacity before earnings | **Ground-Truth Desk:** a thermal tracker plus the *on-chain thermal camera* (unlocks, miners, mints, protocol revenue) | `apex/ground_truth/` (G1-G3) |
| V10 | sammy_investss: "night trading" | Overnight vs intraday returns (Lou, Polk, Skouras, JFE 2019); the +138M% is gross of costs | **Session Desk:** 24/7 HL stock perps overnight, cross-sectional tug of war, crypto session drift | `apex/sessions/` (S1-S3) |
| M7-M10 | Push further | Multi-launchpad sniper, CEX-listing sniper, KOL-wallet copy, unlock shorts | **Build** on the shared speed stack | `apex/meme_desk/` |
| SWEEP | Every existing book, study, idea family and system | Re-read with the stance: inverses, near-misses, stalled data, sizing, execution, locks | **Top 10 actions** (section 14C), led by same-day carry + server, "buy the breakers", fade size ramp | Existing modules |
| H1-H16 | Detective file | Holes and loops: trade against wash traders and bundlers, real market-making, own markets, funding loops, flow calendar, speed holes | **Build**, each as its own trial | Several (section 14B) |

---

## 1. V1: the rate-of-change reset (build first: a clean mechanism, and the data is already on the PC)

**What the clip says** (captions, verbatim fragments):
- "I monitor rate of change ... rolling ... what's the percentage performance in this stock or this index over the last 50 days."
- "If something gets to 100 and 50 days later it's at 100, it just went to zero in terms of rate of change."
- "I only care about them if they're above the 200-day moving average and the 200-day moving average is pointed upward."
- "I want to be riding a trend that lasts for three months."
- "So I'm looking for rate of change which just reset close to zero after being higher. It's above the 200-day moving average, so it's consolidated and wants to go higher."

**Mechanism.** In an established uptrend, the trend is the asset's real driver (flows, earnings revisions, adoption). A 50-day consolidation lets that momentum decay to zero without breaking the trend. Entry there buys a pause in a trend at a lower price than buying the breakout, with a defined trend filter. The counterparties are short-horizon sellers taking profit after the run, and mean-reversion traders fading the earlier strength.

### Exact rule (all named constants)

`d` = daily close. Decision at the close, fill at the next session's open (or the next close; register one and say which).

- `ROC50 = close / close[50] - 1`
- `ROC_PEAK = max(ROC50 over the last 60 days)`
- `MA200 = mean(close, 200)`; `MA200_SLOPE = MA200 / MA200[20] - 1`

**Entry (long only)**, all true:
- `close > MA200`
- `MA200_SLOPE > 0`
- `ROC_PEAK >= PEAK_MIN`
- `|ROC50| <= RESET_BAND`

**Exit** at the first of:
- close below MA200;
- `ROC50 <= -STOP_ROC`;
- `MAX_HOLD = 63` sessions (the "three months");
- a trailing stop of `TRAIL_ATR × ATR(20)`.

**Sizing:** inverse volatility per instrument, book vol-targeted to 10%, per-instrument cap.

**Parameter grid, small and fixed before any run:**
- `PEAK_MIN` ∈ {10%, 20%}
- `RESET_BAND` ∈ {2%, 5%}
- `TRAIL_ATR` ∈ {3, none}
- `STOP_ROC` = 10%

These are defined per asset class. Crypto vol is about 3× equities, so scale the bands by each instrument's own 1-year ROC50 standard deviation rather than tuning per coin. That is the per-market approach the owner asked for, done without overfitting: one rule, with thresholds in volatility units.

### Universes (one rule, three books, each its own trial)
1. Crypto: Binance USD-M perps, all 858 incl. delisted (`apex/hl_multi.py` dates/costs/funding). Development 2022-03-01..2024-12-31, holdout 2025-01-01..2026-09-30.
2. Hyperliquid xyz builder perps (US stocks, indices, gold, oil): ETF and stock closes as stand-ins. Development 2007..2018, holdout 2019..2026-09. These are the same stand-in dates cluster 80 used, so **declare that** and use cluster 80's spell-matched control.
3. MT5 (IC Markets) indices, metals and FX majors from the PC terminal's daily history (read-only). Swap/financing charged at the broker's rates.

### What APEX already knows (avoid fooling ourselves)
- **Cluster 80 `index_dip`** (RSI(2) dip above the 200-day, held ≤10 days) **failed**: Sharpe 0.04. ROC-reset is a different, slower entry (a 50-day reset with a 3-month hold), but it lives in the same family. The **control must be the long-only spell-matched random-date control** (HL_EDGE section 30-ish "long-side bar"): long-only books earn drift by chance.
- `ma50_trend` (HL_EDGE 93) and the Bayesian trend band are in the stack. Report correlation with both. A copy of what we already hold adds nothing.

### Pass bar (fixed before the run)
- Development Sharpe > 0.75; positive one day late and at double cost.
- Above the spell-matched control mean + 2 SD.
- Maximum drawdown < 25%; at least 100 trades.
- Holdout opened once: Sharpe > 0.5, with both stresses positive.
- What a pass earns: a forward paper sleeve, then the owner's decision.

### Combinations if it fails alone (register each as its own trial; don't test until the solo verdict is in)
- **Trend gate for the carry:** hold carry longs only in coins whose ROC-reset or MA200 state is "uptrend consolidating". The carry lost in 2024-25 partly by holding falling coins long.
- **With the weekend fade:** fade only weekend moves *against* the ROC-reset trend.
- **With wallet_book:** take ROC-reset entries only when the vetted large wallets net-lean long (cluster 39's crowd data).
- **Regime switch:** run it only when BTC itself is above a rising MA200 (`apex/regime_gate.py`).

---

## 2. V2 + V3 + V4: the pump.fun machine, reverse-engineered, and Meme Shield, the desk's gatekeeper

### What the clips document (frames and cited sources)
- **Factory (V2, mintyscans, citing The Smart Ape, 27 Oct 2026):**
  - one wallet launched 1,727 coins in 59 days (about 30 a day); a predecessor wallet launched 992 before it;
  - an on-chain analyst traced both to one network of 43 wallets: 32 issuers, 8 relays, 3 bundlers, 2 collectors and 1 vault;
  - the network has launched over 6,855 coins this year.
- **The playbook (V2):**
  - a tweet goes viral, and about 8 s later a coin named after it is live;
  - in **the same block** (about 0.4 s), the creator's CREATE plus 3 bundled BUYs;
  - the **median time from launch to the creator's dump is 3 s**;
  - most coins die;
  - the money collects in one wallet: $1.06M USDC, 188 transfers in, 0 out.
- **Sniping and insiders (V3, exy_crypto, citing Bubblemaps, Arkham and Bitquery):**
  - one wallet bought $1.09M of $TRUMP in the first second and made about $109M; Bubblemaps alleges an insider link and the owner denies it;
  - snipers (Banana Gun, BonkBot) pay **Jito tips** to land in **block 0**; one paid about $84K (Arkham: 357 SOL, about $78K);
  - a linked wallet bought $5M of $LIBRA and sold 40 min later for +$496K;
  - Bitquery: snipers present in block 0 of **28%** of pump.fun launches; dev bundles made **at least $579M** across 8.2M coins.
  - Its checklist: GMGN sniper and bundler tags, top-10 holders %, and a Bubblemaps cluster over 30% means "you're the exit".
- **Fake wealth (V4, kazscales, citing The Defiant):**
  - a 3-hour-old wallet creates $KIMCHI on 20 Oct 23:00:15 UTC;
  - **in the same second** it buys **79% of supply for about 86 SOL**;
  - **57 s later** it sends **75% of supply** to "Kimchi's" wallet;
  - Kimchi posts 6.0 s after the mint, and pump.fun posts an ad 77.9 s after the mint, "made $32,000,000 in 30 mins";
  - on the chart: $21.5M (75%); real liquidity in the pools: about $1.3M.

**What it means for APEX.** The memecoin primary market is adversarial and fast. The first seconds belong to whoever has the best information and paid block priority, and "market cap" is often 10-20× the cash that can actually be withdrawn. That's the game, and APEX plays it to win: **Meme Shield** tells us which launches are traps, so the Meme Desk (2B) only buys clean ones, exits the moment insiders move, races the factories where we're faster, and shorts the rot where it's perp-listed. Without the shield we are the exit liquidity; with it, we're the fast money.

### `apex/meme_shield.py`: scoring, gatekeeping and exit triggers

Input: a Solana token mint. Output: a score and per-check flags with evidence (signatures, slots), cached and stamped with its read time.

| Check | Data (Solana RPC via a provider such as Helius; pump.fun program logs; Jito bundle info; optional Bitquery) | Default fail threshold |
|---|---|---|
| **Deployer history (factory)** | All `create` instructions by the deployer and by wallets funded by it, within 3 hops | Deployer or its funding parent created ≥ 20 tokens in 30 days |
| **Network membership** | Funding-graph clustering: SOL/USDC transfers among deployers, relays, bundlers, collectors | In a known factory network (seeded from published lists like the one in V2's comments, then expanded by graph) |
| **Same-block bundle** | Buys in the creation slot or the same Jito bundle as CREATE | ≥ 1 non-deployer buy in the creation slot (our own M1/M2 fills excluded), or bundle buys > 10% of supply |
| **Sniper share** | Buyers in slots 0-2 tagged as known sniper programs (Banana Gun, BonkBot routers) | Snipers hold > 10% of supply |
| **Deployer self-buy** | Deployer and cluster buy in the first second | > 20% of supply |
| **Supply hand-off** | Large transfers out of the deployer within 120 s (the V4 pattern) | > 25% of supply to one wallet |
| **Concentration** | Top-10 holders excluding pool and burn | > 30% |
| **Cluster share** | Holders linked by funding graph | > 30% (the Bubblemaps rule) |
| **Paper vs real** | Fully diluted value vs SOL/USDC actually in the curve or pool | FDV / real liquidity > 15× |
| **Authorities** | Mint authority, freeze authority, LP lock or burn | Any authority live or LP unlocked |
| **Dump clock** | Creator sell time after launch | Creator sold within 60 s |
| **Social timing** | Coin created within 60 s of a matching viral post (V2), or influencer post within 10 s of the mint (V4) | Flag (evidence, not an automatic fail) |

Build notes:
- Pure functions over recorded data, so they can be tested.
- A recorder (`meme_recorder.py`) logs every new pump.fun mint, its first 120 s of trades and the shield score, append-only, with a data contract.
- The shield itself holds no key. It scores; the desk trades.
- **Speed matters:** the instant checks (deployer history, funding parent, dev-buy size, metadata) must decide within 50 ms of the create event. The slower checks (concentration, clusters, hand-off, dump clock) run continuously after entry and act as **exit triggers**.
- Run it on the meme-desk server (Frankfurt, Amsterdam or NY), close to Jito and the leaders.

**Verification:**
- **Label check:** the shield must flag $KIMCHI, the V2 factory coins, $LIBRA and published rug lists before the dump.
- **Calibration:** on 1,000 recorded mints, the share dead at 24 h falls as the score rises.
- **No future information:** each check uses only data stamped before its decision slot.

---

## 2B. THE MEME DESK: aggressive trading modules (owner-approved 2026-11-28)

APEX becomes a fast, aggressive **buyer and seller** on pump.fun and Solana memes, competing on speed, information and discipline, like the snipers in the videos. Every module below is on the trading side of hard line 1.

### M1: Block-0 sniper
**Edge:** first in on launches whose deployer has a good track record.
- **Feed:** Solana Yellowstone gRPC (Helius LaserStream or Triton), subscribed to pump.fun `create` instructions. Target under 50 ms from create to decision.
- **Instant filters** (all before the buy):
  - deployer wallet history: not a factory (fewer than 20 launches in 30 days), and its earlier tokens survived or graduated;
  - the funding source isn't a known factory or rug cluster;
  - the dev's buy is under 5–8% of supply;
  - name, ticker and metadata quality score;
  - socials present.
- **Entry:** a Jito bundle buy in the creation slot or slot +1, with a dynamic tip. Fixed size per snipe, 0.2–0.5 SOL to start.
- **Exit ladder:**
  - sell 50% at 2×;
  - trail the rest, with a 35% drawdown from peak;
  - **instant full exit if the dev or the top-5 wallets sell**, or if a shield exit trigger fires;
  - hard time stop at 10 min unless the token has graduated.
- **Risk:** daily loss cap, a cap on concurrent snipes, and a kill switch on 5 straight losses.

### M2: Ride-the-factory (latency war)
**Edge:** factory tokens are pumped by the factory's own bundle, then dumped a median ~3 s later.
- Detect the factory signature: a known deployer cluster plus same-block bundled buys.
- Buy in the **same slot** as the factory bundle and sell in slot +1 to +3, **before** the factory dump.
- It runs only if measured fill latency beats the dump. Shadow-test first. If the median exit lands after the dump, the module stays off until latency improves; it isn't deleted.
- We only buy and sell. We never fund, run or coordinate with the factory.

### M3: Smart-wallet copy
- Rank wallets by realised P&L, win rate and hold time on pump.fun tokens over 30 and 90 days. Drop factory wallets and bundlers, which look smart but are insiders.
- Copy the top 20–50 within the same slot via Jito. Exit when the copied wallet sells, or on M1's ladder, whichever comes first.
- Rotate the list weekly and re-score. Each wallet's edge must hold **at our real follow delay**.

### M4: Graduation momentum
- When a token completes the bonding curve and migrates to PumpSwap or Raydium, liquidity jumps and a new crowd arrives.
- Enter on migration if Meme Shield passes: holder top-10 under 30% and no cluster. Ride the first 5–30 min with a trail.

### M5: Short the rot (Hyperliquid meme perps)
- When a perp-listed meme shows on-chain rot (whales distributing, top-10 rising past 35%, dev wallets moving to CEXs, FDV/real liquidity over 15×), go short the HL perp, delta-sized, with a tight stop. This runs on APEX's existing HL rails.
- Check HL_EDGE section 117 (`meme_perps` failed on generic signals). This is a distinct, on-chain mechanism, registered separately.

### M6 (optional): An honest launch
- If we launch a token, it's disclosed: supply and dev allocation public, no hidden wallets, no pre-bundle. That's legal, clean marketing, and could tie into Intafaced. It's the owner's call; it isn't a trading module.

### Meme Desk infrastructure (owner's accounts and money)
| Need | Suggested | Why |
|---|---|---|
| Solana RPC + gRPC stream | Helius (Business tier) or Triton | Launch feed under 50 ms |
| Jito block engine | Jito bundles, region-matched | Getting into slot 0 |
| Server | Frankfurt, Amsterdam or NY. **Not Tokyo** for this desk (Tokyo stays for HL) | Latency to Solana leaders |
| Hot wallet | A dedicated Solana wallet with a **capped balance**, kept separate from everything else | Limits the blast radius |

Creating and funding the wallet is the owner's act (hard line 2).

### Meme Desk verification ladder (fast, not timid)
1. **Shadow (3–5 days):** every module logs the fill it *would* have got, from real slot data, plus the exit it would have taken. Measure latency against the factory dump for M2.
2. **Micro-live (7 days):** real SOL at the minimum size, with a hard daily cap. **This needs the owner's go.**
3. **Scale:** each module scales only on its own net P&L after tips and fees, with drawdown inside its cap. A losing module gets cut or re-coupled (section 8), with no rescue tuning.

---

## 3. V5: the "8 Grok agents" floor, built as the Meme Desk shell

From the frames:
- **Agent 01, market scanner:** new coins 24/7 from X, DEXes and launchpads ("847 tokens scanned").
- **Agent 02, scam and rug filter:** a "laser gate" on LP lock and mint authority; "honeypot / unlocked LP" rejected.
- **Agent 03, whale monitor:** "smart money live tape" with win rates of 86-94%, and a "whale confluence" trigger for the sizer.
- **Execution:** "auto-executes when all checks pass" in "380 ms" ("64 trades, 43 wins").
- **Agent 06, exit manager:** take profit and stop loss.
- **Agent 08, head desk:** oversees everything and sends "high-conviction" approvals to the owner's phone.

The headline is "$8,700 in 1 week", but the **frame's small print reads "CREATOR REPORTED 7-DAY P&L +$152"**. The architecture is sound; the returns claim is not evidence. We build the architecture and measure our own returns.

APEX mapping:

| Their agent | APEX equivalent | Build |
|---|---|---|
| Scanner | `meme_recorder` (gRPC launch feed) + `fresh_flow`, `gate_recorder` | Solana gRPC create feed, DEX new pairs, graduation events |
| Rug filter | **`meme_shield`**: far stricter than LP lock + mint auth | Build (section 2) |
| Whale monitor | `wallet_book`, `copy_book`, `whale_exit`, extended to Solana | **M3** ranker, vetted at our real follow delay |
| Sizer | `apex/desk/risk.py` | Fixed SOL per trade, caps on concurrent positions and daily loss, meme book cap |
| Executor | `apex/desk/execution.py` spine + **new Solana/Jito adapter** | Build: Jito bundles, dynamic tip, slippage caps, pre-send simulation, idempotent |
| Exit manager | client-side exits (no exchange stops on DEX) | M1 ladder, dev/top-5 sell trigger, liquidity-drain exit, time stop |
| Head desk + phone | Control Center v2 + Telegram alert bot | Live P&L per module, kill switch on the phone. **Per-trade approval is off by default once a module has the owner's go** (speed is the edge); optional "high-size needs a tap" threshold |

---

## 4-5. V6 (Bitcoin double-spend defence) and I1 (code mode)

### 4. V6: "no key needed to reverse a Bitcoin payment" (defence, not strategy)

The clip is a frozen title card (hamonis.io, "Hacking smart contracts"), with attacker, victim, coin and key figures. The known technique matching the title is **double-spending an unconfirmed transaction**: the payer broadcasts a payment, then replaces it with a higher-fee transaction to themselves (replace-by-fee, or a race to miners), so a merchant who released goods on **0 confirmations** loses the money. **APEX and Intafaced rule:** never credit BTC on 0 confirmations. Credit after N confirmations, scaled to size (e.g. 1 for small, 3 for medium, 6 for large). Watch the mempool for conflicting spends. Treat RBF-flagged inbound payments as unconfirmed. Resend the full video if it covered something else; this one showed only one frame.

### 5. I1: Claude Code "code mode" (tooling)

Per the screenshot: with `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1`, Claude writes a short JavaScript snippet that makes several tool calls in one go, inside the session, still subject to permission rules and hooks. It is unverified here and marked experimental. It could speed up builder agents on the PC (fewer round trips). **Don't** enable it for anything touching the live checkout until it has been tried on a branch; permission hooks must still block order and key files.


## 6. Shared verification standard for every module

1. Register in `docs/pending/<name>.md`, then `HL_EDGE`, **before** any real-data run. The trial count rises (310 as of 2026-11-21).
2. A data contract for each new recorder (`docs/DATA_CONTRACTS.md`), and the lookahead perturbation test for each signal.
3. Costs by venue:
   - crypto perps: 4.5 bp taker plus measured slippage, and funding;
   - MT5: spread, commission and swap;
   - Solana: priority fee, Jito tip, curve price impact, and pump.fun's trading fee (check the current fee schedule).
4. Controls: random-date, random-coin or spell-matched, as each section says. For the Meme Desk: a random clean launch at the same delay.
5. Ladders:
   - paper or shadow, then testnet or demo or micro-live, then scale, each needing the owner's go before real money;
   - MT5: demo trading only (owner decision 2026-11-28); live MT5 stays read-only;
   - the Meme Desk follows its own fast ladder (section 2B).
6. Every live path gets: a kill switch visible on the phone (audit A9), loss caps, idempotent orders and reconcile.

## 7. I2: the five "secret desks", translated to what APEX can actually trade

| Desk | Real-world edge | APEX analogue | Verdict |
|---|---|---|---|
| **Weather derivatives** (Citadel) | Better forecasts than the market's on temperature and precipitation | **Kalshi/Polymarket daily-temperature and weather markets** priced against free model forecasts (NOAA GFS and NBM, ECMWF open data): buy the bucket the ensemble says is underpriced | **Strongest new idea.** Clear mechanism (retail prices vs ensemble probability), cheap data, daily independent events. Accounts are on the checklist (Kalshi needs a US entity; Polymarket has country limits; flag once, owner decides). Research starts now on recorded prices plus archived forecasts |
| **Electricity congestion** (DE Shaw) | Predicting grid bottlenecks (nodal price spreads) | No access to power markets. The crypto analogue is **congestion in cross-venue capital**: funding and basis gaps when capital can't move fast (bridges, withdrawal pauses) | Covered by `cross_venue` (HL_EDGE 270), waiting on Bybit/OKX data |
| **Catastrophe bonds** (Nephila) | Paid to insure rare disasters | Selling tail insurance: option selling (`vol_premium`, 118: Sharpe 1.13 but failed on drawdown) or on-chain cover (Nexus Mutual style). Sell vol only when the ROC-reset/MA200 regime is calm-uptrend, with a long-tail hedge paid out of the premium | **Re-register on real Deribit data** with the wing hedge and regime gate (14C, top-10 #4) |
| **Dark pools** (Morgan Stanley) | Reading hidden block flow | **Hyperliquid TWAPs** (we record them: `declared_flow`, `twap_lifecycle`), **large-wallet positions** (`wallet_book`), Deribit block trades | Partly built. Next: "a big TWAP is working, so trade with it for its remaining duration", registered |
| **Distressed debt** (Oaktree) | Buying claims below recovery value | **Crypto distress:** stablecoins and LSTs that depeg with a credible redemption path, bankruptcy claims (FTX-style), and coins being delisted (the futures-delist study failed, HL_EDGE 140) | Register a "depeg with redemption" study: buy at under 0.97 with on-chain redemption at 1.00 available within N days |

## 8. Creative couplings (when a sleeve fails alone, before giving up)

Each is a separate registered trial, run only after its parts have solo verdicts:
1. **Shield × perps:** meme_shield's concentration score as a *short* signal on newly listed Hyperliquid meme perps.
2. **ROC-reset × carry:** the trend filter decides which carry legs are allowed.
3. **Whale × ROC-reset:** an entry needs vetted-wallet confluence, as V5's "whale confluence".
4. **TWAP × fade:** never fade a weekend move into a working TWAP on the same market.
5. **Weather × energy builder perps:** extreme-heat ensembles, then the xyz oil/gas perp drift. Test only if the weather recorder exists.
6. **Distress × carry:** depeg events often bring extreme funding, so pair the depeg buy with the funding leg.
7. **Shield × M1 × M3:** a sniper entry with smart-wallet confluence in the same slot gets 2× size; a shield exit trigger overrides everything.
8. **M2 inverse:** if we can't beat the factory dump, use the factory signature as a "never buy" list for M1, M3 and M4. That alone removes most of the rugs from the book.

---

## 9. The APEX desk map (everything in one view)

| Desk | Modules | Venues | Shared infrastructure | First step |
|---|---|---|---|---|
| **Trend** | V1 ROC-reset; bayes_band (running) | Binance perps, HL xyz, MT5 (demo) | Existing data on the PC | Register + run V1 |
| **Carry** (running) | carry, carry_sameday, carry_glide_late, cross_venue | HL, Binance, Bybit, OKX | Existing | `carry_sameday` forward record + server (14C #1) |
| **Fade and shocks** (fade running) | Weekend fade + 133-135, buy the breakers, cascade-follow | HL xyz builder markets, HL perps | Existing | Size ramp from 2026-11-29 (14C) |
| **Meme** | Meme Shield, M1-M10 | pump.fun, letsbonk, Base, BSC, HL meme perps | **Speed stack** (gRPC, Jito, priority fees, simulation) | Launch recorder |
| **Liquidation & Oracle** | O1-O4 | Kamino, MarginFi, Drift, Aave, Morpho, Euler, HL | Speed stack + flash loans | Liquidator shadow |
| **Rate** | R1-R3 | IBKR (SPX box), Deribit, Aave/Morpho/Kamino, perps | Rate recorder | USD rate map |
| **Ground-Truth** | G1-G3 | HL xyz, MT5, crypto perps | Earth Engine + on-chain indexers | Unlock and team-wallet tracker |
| **Session** | S1-S3 | HL xyz, crypto perps, MT5 | Existing 1-min data | Session decomposition |
| **Prediction markets** | Weather (I2) | Polymarket, Kalshi | Forecast archive | Weather recorder |
| **Flow** | TWAP-follow, depeg-with-redemption (I2) | HL, stablecoins | Existing recorders | Register |

---

## 10. V7: the "stock market loan glitch" (box spread) → the RATE DESK

**What the clip says** (betterwavefinance, captions):
- "Sell a box spread": 4 options trades, 1 position. "Cash lands in your account right away. That cash is your loan."
- At expiration the legs cancel, "and you're left with 1 small, fixed loss, known on day 1 = your interest payment". No credit score is involved.
- The numbers it gives: a box is priced at "2-year Treasury yield + about 0.4%, roughly 5% today", against a 7.3% mortgage. That's $4,800-5,000 a year in interest on $100k, vs $7,300.
- Fine print:
  - use European style only (SPX), which "settles only at expiration";
  - American style "can be assigned early, can blow up your account";
  - it's backed by your investments, so a broker must approve you, and a drop in account value means a margin call.

**Is it real?** Yes; it's an institutional financing tool, not a glitch.
- The NY Fed found the box rate ran 35 bp above Treasuries on average from 1996 to 2023, spiking to about 130 bp in October 2008.
- Cboe says that in June 2025 median broker margin rates were 10.95% while the SPX box rate was 4.19%.

**Mechanism.** Selling a box = borrowing at the options market's implied rate. Buying a box = lending at it. The price of the box *is* an interest rate.

**Why APEX cares: capital is the raw material of every strategy.** Our carry desk earns funding (10-20%+ in good regimes) on capital that costs us nothing but opportunity. If we can borrow at ~4-5% and deploy into carry earning more, the spread is profit on capital we don't own. And when funding is low, we can *lend* idle cash at T-bill + 10-55 bp, per Cboe, instead of holding dead USDC.

### R1: The USD rate map (recorder, build first)
One recorder, every USD rate APEX can touch, stamped every hour:
- **TradFi:** SPX box implied rate (1m/3m/1y), T-bills, SOFR.
- **Crypto options:** a **Deribit box** on linear USDC-settled BTC/ETH options (also European style) gives crypto's implied USD rate.
- **Crypto lending:** Aave/Morpho/Kamino USDC supply and borrow, sUSDe and other yield-bearing stablecoins.
- **Perp carry:** HL/Binance/Bybit/OKX funding and quarterly basis.

Output: a live "cheapest money vs most expensive money" table on the Control Center.

### R2: Rate arbitrage (trade)
- **Borrow cheap, lend dear.** When `(best carry or lending rate) - (cheapest borrow rate) > costs + RATE_EDGE_MIN` (e.g. 4%/yr), fund the carry book from the cheap leg.
- **Crypto box vs funding.** If the Deribit box implies 6% and HL funding pays 18% annualised on a delta-neutral leg, the box is the cash leg of a three-leg arb. If the box implies *more* than funding, lend via the box instead.
- **Box-rate spikes** (stress events, like 2008's 130 bp) are a regime signal: money is scarce. Cut leverage across APEX and lend into the spike.

### R3: Cheap leverage for proven sleeves only
- Once a sleeve has passed (carry_sameday, say), it may be financed at the box rate rather than run unlevered. The cap: total borrowed is never more than 50% of the sleeve's equity, and leverage is cut automatically if the box rate - carry spread goes under 2%.

### Accounts and risk
- SPX boxes need a US options broker with portfolio margin (Interactive Brokers serves non-US residents). The Deribit box needs a Deribit account (already on the venue list).
- Risks:
  - Deribit is an offshore exchange, not OCC-cleared; that is counterparty risk, so cap it;
  - margin calls if the collateral drops;
  - the box legs must be **European only**, never American (the clip's own warning).
- Verification: R1 records for 2 weeks. R2 is registered as a trial with a cost model (option spreads cross 4 legs; fees per leg). Paper first, then the owner's go.

---

## 11. V8: Mango Markets and oracles → the LIQUIDATION & ORACLE DESK

**What the clip says** (defi_onez; the file is the first 60 s of a 1:38 clip):
- A crypto token jumped 1,300% in about 20 minutes (on-screen source: US prosecutors; SEC figure about $116M; October 2022).
- "Then someone borrowed $110 million against it."
- Blockchains can't see real-world prices, so they use **oracles**, messengers that bring real-world data in. Almost all of DeFi (loans, liquidations, trading, stablecoins) depends on them. "If the oracle is wrong, everything acts on it."
- "Some oracles read several markets. But what if those markets can be pushed?" Mango Markets on Solana; a trader pushes up its small token, MNGO.

**What happened.** In October 2022 Eisenberg took offsetting long and short MNGO perp positions across his own accounts on Mango, pushed the price, and borrowed $110M+ against the inflated collateral.
- A jury convicted him in April 2024.
- In May 2025 the judge vacated the fraud and manipulation convictions and acquitted him on wire fraud. The reasoning was that Mango was permissionless and automatic, with no rules he lied about, and that New York was the wrong venue. DOJ could still refile two of the charges.

**APEX position.**
- Pushing a price with our own trades, including self-matched accounts, to inflate collateral or trigger liquidations stays out under **hard line 1**. The vacated conviction turned on venue and "no false statement", not a finding that it's legal.
- It also gets you force-settled. Hyperliquid force-closed the JELLY market in March 2025 when someone tried a version of this against HLP.
- It takes money from the lending pool's depositors.

The desk below takes the **other side** of oracle risk, which pays and stays clean.

### O1: Liquidation hunter (strongest)
- Run liquidator bots on lending protocols:
  - Solana: Kamino, MarginFi, Save, Drift;
  - EVM: Aave, Morpho, Euler, Spark.
- Liquidators get paid a **protocol-set bonus (typically 2-10%)** for closing underwater loans. The protocols *want* this done; it's paid work.
- Capital-light: use **flash loans** to repay the debt, receive the collateral plus the bonus, and sell in the same transaction.
- Edge = speed plus price feeds (the same gRPC, Jito and priority-fee stack as the Meme Desk, which is shared infrastructure).
- Verify by shadow-logging every liquidation we would have won (did our tx land first, and what was the bonus after gas and the swap?) for a week, then micro-live.

### O2: Liquidation-cascade trading on Hyperliquid
- HL positions are public. Build a **liquidation map**: the price levels where large clusters of leveraged positions get liquidated (`wallet_book` already tracks the big wallets).
- Trades:
  - **front-run the magnet:** price near a dense long-liquidation cluster with momentum toward it → short into it, covering at the cluster;
  - **ride the chain:** when one cluster fires, hold with the move toward the next dense cluster. **Don't** fade the wick: APEX already tested fading cascades (C244) and it failed, because cascades continue.
- Register as two trials; control = random levels at the same distance.

### O3: Oracle-lag trading
- Many protocols price off Pyth or Chainlink feeds that only update after a **deviation threshold** (e.g. 0.5%) or a **heartbeat**. When the CEX price has already moved past the threshold and the on-chain price hasn't updated, a protocol quoting off the stale oracle offers yesterday's price.
- We **only take prices the protocol offers; we never touch the oracle or its source markets.** Some protocols' terms forbid this; flag once per protocol, then the owner decides.
- Verify: measure the lag distribution per feed and per protocol, and the fill we'd get, net of fees, in shadow.

### O4: Manipulation radar → fade it
- Watch for Mango/JELLY patterns live:
  - a thin token pumped hard on the venues that feed an oracle;
  - one account holding a huge position in a low-cap HL perp;
  - collateral concentration on a lending market.
- Trades:
  - **fade the pump** once the attacker's position is visible;
  - **short the victim protocol's governance token** when bad debt prints;
  - an **APEX self-defence** rule: never hold size in an HL market under attack (venue settlement risk, as with JELLY).

---

## 12. V9: "They scan AI roofs to make money" (thermal satellites) → the GROUND-TRUTH DESK

**What the clip says** (plainread):
- A site, "Cluster-04", was listed as "LIVE" while showing "THERMAL: 0%".
- Satellites at about 327 miles altitude read rooftop heat with thermal IR sensors. Before/after frames: Sep 2023 empty, roof -2°C; Sep 2026 "RUNNING", roof +9°C.
- A "50 MW listed as operational" site in Vineland, NJ (image 9 Mar 2026) showed "coolers: no heat, thermal: stone cold".
- The payoff: "AI cloud stock -16%", "one delayed data center" at the earnings call. The "cold roof was seen weeks before".
- It ends on a plug for **previct.ai**: an advert, and its claims are unverified.

**Mechanism.** Companies announce capacity; physics tells the truth earlier. Heat = power = chips running = revenue. The edge is **seeing reality before the headline or the earnings call**, the classic hedge-fund alt-data play (as with parking-lot counts).

### G1: AI-infrastructure thermal tracker
- Free data:
  - **Landsat 8/9 TIRS** (thermal, ~100 m pixels, 8-day combined revisit);
  - **ECOSTRESS** on the ISS (~70 m thermal, irregular passes);
  - **Sentinel-2** (10 m visual: construction progress, new cooling units);
  - **VIIRS** night lights.
  - Use Google Earth Engine or USGS (free accounts).
- Build: a registry of announced AI data-center sites (company, MW, claimed status, coordinates), each scored over time: roof temperature vs surroundings, change in heat footprint, construction progress.
- Signal: **claimed-vs-observed gap** per company before each earnings report.
- Trade:
  - long or short the company's stock perp on Hyperliquid's xyz markets, where listed, otherwise MT5 CFDs on demo, into earnings;
  - long when observed capacity runs ahead of guidance, short when "operational" sites are cold.
- Honest limits:
  - few earnings events per year means a small sample;
  - 100 m thermal pixels need big sites;
  - cloud cover;
  - the event study must use **point-in-time** imagery only.
- Fill the sample out with more names: hyperscalers, AI clouds, BTC miners pivoting to AI hosting.

### G2: The on-chain thermal camera (the crypto version: same idea, better data)
On-chain, the "roof" is public in real time. Same principle (reality before the headline):
- **Token unlocks:** team and VC wallets moving tokens to exchanges ahead of an unlock or a sale → short the perp.
- **Miner stress:** miner wallet outflows to exchanges, plus hashrate per pool → BTC pressure and miner stocks.
- **Stablecoin mints:** Tether/Circle treasury mints and flows to exchanges → risk-on flow coming into BTC/ETH (time it, with a decay window).
- **Protocol reality:** fees and revenue on-chain vs the narrative (the "Cluster-04 is LIVE but cold" of DeFi). Short tokens whose usage is collapsing under a pumping price.
- **Exchange reserves:** large withdrawals from a CEX before news.

Each is its own registered trial using **only** data stamped before the decision.

### G3: Grid and permits (TradFi ground truth, cheap)
- Grid interconnection queues (PJM/ERCOT), utility filings, building permits and job postings for the same site registry. They cross-check the thermal signal.

---

## 13. V10: "Stop day trading, try night trading" (overnight returns) → the SESSION DESK

**What the clip says** (sammy_investss):
- "$MU (Micron): BUY at close, SELL at open, every day: +138,330,342% while you slept." It cites the Journal of Financial Economics, 2019.
- "Now do the opposite" (hold only intraday): **-99.2%**.
- "Not just Micron: researchers found the same pattern across the entire market" (AAPL, NVDA, TSLA, AMZN).
- "Two crowds": small investors trade the open and close, and the stock is up overnight; institutions trade during the day, and it's down intraday.

**The paper is real:** Lou, Polk and Skouras, "A tug of war: overnight versus intraday expected returns" (JFE 2019).
- They find strong overnight and intraday return continuation with an offsetting reversal, lasting for years.
- Across 14 strategies, profits are earned either entirely overnight (momentum and reversal) or entirely intraday, usually with opposite signs.

**What the clip leaves out:**
- +138M% is **gross**: no spread, no fees, no open-auction slippage, every day for decades. Cost kills most of it at retail.
- Part of the "overnight" effect is how the opening price is measured.

So APEX measures it **net**, on venues where it's cheap to trade.

### S1: Stock perps that never close (HL xyz)
- Hyperliquid's xyz builder markets (US stocks and indices) trade **24/7** while the US cash market is shut. Test the tug of war directly: hold long only from 16:00 to 09:30 ET plus weekends, flat in cash hours, using maker orders.
- Compare with intraday-only and with buy-and-hold. Include funding (it can eat the overnight drift if longs crowd in) and the oracle behaviour when the cash market is closed.

### S2: Cross-sectional tug of war
- Per the paper, **momentum profits are earned overnight**. On the xyz plus MT5 universe: rank by the past 12 months' *overnight* return, go long the top names only overnight, and short the intraday component where it reverses.

### S3: Crypto sessions (crypto's "overnight")
- Crypto has no close, but it has crowds: Asia, Europe and US hours, the US cash open and close (ETF flows), funding hours and weekends.
- Decompose BTC, ETH and the top-50 returns by session on the 1-minute data we hold; trade only the sessions that carry the drift.
- **Couple with the weekend fade** (weekends are crypto's overnight) and the ROC-reset trend (hold through the "good" sessions only when the trend is up).

**Pass bar:** net of fees, spread, slippage and funding; positive with a one-bar delay and at double cost; beats a random-session control. A gross-only effect gets logged as "real but untradeable".

---

## 14. PUSHING FURTHER: new edges and stronger links

### New Meme Desk modules
- **M7, multi-launchpad sniper.** The same M1 engine on every launchpad, not just pump.fun: letsbonk/Bonk.fun (Solana), Base launchers (Zora, Clanker) and BSC (four.meme). One reputation DB across chains, since a factory moves between launchpads.
- **M8, CEX-listing sniper.** Watch Binance, Upbit, Coinbase, Bybit and OKX listing announcements (APIs and official channels). On a listing, buy the token on-chain or on its HL perp within seconds, and sell into the CEX opening flow. Upbit and Binance listings have historically moved tokens hard. This is trading public information faster, which is legal. Shadow-log the latency and the move.
- **M9, KOL-wallet tracking.** Track the on-chain wallets of big callers and influencers. When a KOL wallet buys *before* the call, copy it in the same slot; exit on their sell. We trade; we don't shill.
- **M10, unlock shorts.** Short the HL perp when a large unlock is due and G2 shows team or VC tokens moving to exchanges.

### Shared infrastructure, many desks
One **speed stack** (gRPC + Jito + priority fees + a co-located server + simulation) serves M1-M10 and O1-O3. Build it once and every desk gets faster.

### Couplings (added to section 8)
9. **Rate × Carry:** box-financed carry only while the R2 spread is above 2%.
10. **Box-rate stress × everything:** a box-spread spike cuts leverage on all sleeves (a regime gate).
11. **O2 as a veto on the weekend fade:** no fade against a move that is still running into dense liquidation clusters (cascades continue, C244).
12. **G2 × M5:** an on-chain rot signal plus team wallets moving to exchanges gives a high-conviction meme/alt short.
13. **S3 × ROC-reset:** enter trend trades in the session with the best measured drift.
14. **O1 × Meme Desk:** memecoin collapses trigger liquidations on lending markets that list memes. The same event feeds both desks.
15. **G1 × S1:** thermal signal before earnings, entered in the overnight session (where S1 says the drift lives).

### Rules for reading any future video or "strategy" clip
1. Ask **who is the counterparty and why are they wrong** (or slow, or forced).
2. Headlines are **gross**: "$8,700", "+138M%", "-16%". APEX measures **net, at our real speed**.
3. If the trick is deception or pushing prices, flip it: **detect it, trade against it, or be the one paid to clean it up** (liquidator, shield, fade).
4. Translate every TradFi edge into its **crypto twin**, where the data is often public and real-time: satellites become on-chain wallets, the box spread a Deribit box, overnight the session or weekend.

---

## 14B. THE DETECTIVE FILE: holes and loops APEX can exploit

**The test for every item here:** the edge comes from a gap in *how a system is designed* or *how other traders behave*, and we trade through it. It never comes from a lie we tell or a price we fake. Everything below passes that test. Each item is a registered trial with shadow first, like every other module.

### Trade against the fakers (the legal twin of bundling, fake volume and dumps)
- **H1, wash-volume radar → short the fake.**
  - Score tokens for fake volume:
    - volume per unique trader;
    - circular wallet flows (A→B→A);
    - buyers sharing one funding wallet;
    - volume rising while the holder count is flat;
    - round-size repeat trades.
  - When the fake volume stops (the market-maker contract ends, the listing is achieved, or enforcement news lands), price collapses. Short the perp if one is listed and blacklist the token everywhere else.
  - The enforcement trigger: in 2025 crypto market maker **Gotbit** pleaded guilty to wash trading and market manipulation and forfeited about $23M, after the FBI's "Operation Token Mirrors" sting. Tokens linked to a busted market maker are a short list.
- **H2, bundler exit tracker.** Bundled wallets from a launch (V2/V4 patterns) sell on a schedule. Track their remaining balances. When a perp-listed token still has a large bundler stack, short ahead of the cluster's exit and cover into it.
- **H3, be the *real* market maker** (the legal version of "creating volume").
  - Quote genuine two-sided liquidity, at our own risk, on new PumpSwap/Raydium pools and new HL listings, and earn the spread and maker rebates.
  - Later, offer disclosed market-making to honest token launches as a paid service, which could become an Intafaced business line.
  - Real volume, real risk, real fees.

### Own the venue
- **H4, deploy our own markets.**
  - Hyperliquid's HIP-3 lets builders deploy their own perp markets and earn a share of fees. **Check the current staking requirement**, which is large.
  - Launchpad creator-fee programs pay creators a cut of real trading fees on honest launches. **Check pump.fun's current terms.**
  - Owning the casino beats playing at it.

### Funding and settlement loops
- **H5, settlement-hour drift.** Binance, Bybit and OKX settle funding at fixed times (the interval varies by symbol), while HL averages the premium over each hour. Measure the price drift into and out of settlement windows; trade the predictable hedge flows.
- **H6, schedule-mismatch carry.** Hold leg A through its venue's settlement and leg B off-schedule, so we collect funding on both venues' timetables. Venues that switch a symbol to a shorter interval at extreme funding create predictable windows.
- **H7, funding caps.** When the premium blows through a venue's funding cap, the perp stays dislocated from spot. Trade the convergence when the cap releases.
- **H8, first hours of new listings.** New HL perps and pre-market ("hyperp") markets often run extreme funding in the first hours. Carry it, hedged on another venue or in spot.

### Predictable flows
- **H9, airdrop and TGE dumps.** Recipients sell at the token generation event (TGE), when the token goes live. Short the HL pre-market or perp into the TGE; points-program end dates work the same way.
- **H10, delisting announcements.** CEX spot delistings force selling while the HL perp keeps trading. This is distinct from the failed futures-delist study (HL_EDGE 140); register it separately.
- **H11, index and rebalance flows.** Announced crypto index or ETF rebalances, and equity index rebalances on HL xyz stock perps.
- **H12, options-expiry pins.** Deribit's Friday 08:00 UTC expiry: big open-interest strikes pin price via dealer hedging. Trade spot and perps into expiry.
- **H13, Korea premium and Upbit listings.** KRW prices run above global prices in mania. Measure the premium as a sentiment signal, and the Upbit listing pop (feeds M8).

### Speed holes
- **H14, backrun arbitrage.** After a big DEX swap knocks a pool off the CEX price, be the first arbitrageur to restore it, in a Jito bundle *after* the swap. The swapper has already traded; we just close the gap. Standard, clean MEV.
- **H15, cross-chain gaps.** The same token or stablecoin on different chains drifts apart when bridges congest (the "power-grid congestion" twin). Trade the gap where both legs can be held.
- **H16, slow prediction markets.** Polymarket/Kalshi prices lag public data (official weather stations, sports feeds, official results pages). Be fastest on **public** sources. We never trade on leaked non-public information.

### Where the line stays (so no agent builds the wrong thing)
**Not built, by owner request or otherwise:**
- launching tokens through hidden bundled wallets;
- wash trading or "creating volume" with our own accounts;
- coordinated pumps and dumps on buyers;
- pushing oracle prices.

These are hard line 1. Wash trading is prosecuted as fraud and market manipulation (Gotbit above); exchanges and venues claw back and force-settle (JELLY). And it takes money from real people by lying to them about demand. Every item in this section exists to make money **from** that behaviour, not by doing it.

---

## 14C. FULL-APP SWEEP: every strategy and system already built, re-read with the operating stance

**Scope.**
- Source: every book, sleeve, registered study, idea family and runtime system in the repo, read from the latest copy here: `master` at d8cb627, HL_EDGE through 141, `docs/audit/STRATEGY_TABLE.md`, `docs/IDEA_TRIAGE.md` and `docs/pending/` (67 drafts).
- Not covered: the PC has had work since Nov 21 (other agents' merged PRs, sprints 4/5). Re-run this sweep against the live repo when the PC is back; anything new gets the same treatment.

**How to read this.** The stance says don't self-sabotage. That never means re-scoring an old result with a looser bar after seeing it: that's how APEX would fool itself and lose real money. "Pushing" an existing strategy means one of these seven moves, each a **new registered trial** where it touches signals, or a **fix** where it's a bug or a plumbing gap:

1. **Invert** a strong failure. A significantly *negative* result is information.
2. **Re-register** a near-miss whose failure measured something other than the idea (inherited leverage, a throttle, a lag, a bug).
3. **Unblock** a study that's waiting only on data, an account or a server.
4. **Right-size** a sleeve that runs far below its own evidence, or above it.
5. **Fix execution** where the live book keeps less of the edge than the research.
6. **Re-route** an idea that failed on one venue or timeframe to the venue where its counterparty actually lives.
7. **Lift a self-imposed lock** (a registration that said "the opposite will not be tried") when the owner's directive is the stated reason.

---

### A. Books that trade or are set to trade

| Strategy / book | Where it stands | Where we've been holding back | Push-further action |
|---|---|---|---|
| **Carry** (core of `stack_core`) | Same-day record Sharpe 1.34, but the **live form trades a day late** (development 0.01; 0.69 over 2024-26, almost all of it 2026). Regime-dependent (2024-25 weak, 2025-26 about 1.14). | The edge is being thrown away by **plumbing**: a one-day-late signal, then fills 6-26 h after the decision (S02). The research says Tue-Thu rebalances beat Monday's (not evidence; chosen after looking). | **(5) Fix execution first:** `carry_sameday` (137) feeds HL's own same-day `predictedFundings`. Start its forward record the day the PC is up; switch the live carry to the same-day signal on the owner's go once its phase-A coverage gate passes. Move the loop to the Tokyo server so fills land at decision time. **(2)** `carry_timing` (132) failed its holdout only on drawdown, 10.11% against a 10% bar, and that drawdown came from inherited 3× throttle leverage, not the idea: re-register the seven-tranche form at 1× (fresh, forward-only). **(6)** Gate carry with the trend (V1 ROC-reset / MA200) and the box-rate stress signal (R2); finance it at the R1 cheapest rate once it passes. |
| **5× carry multiplier** (testnet) | 3.33× the evidence cited (P1); no record at 5×. | The opposite of self-sabotage: **untested leverage**. | **(4) Right-size to evidence:** run what the record supports, and scale on the forward record with a pre-set ramp. Leverage is earned, not assumed. |
| **Throttle and exchange stops** | The throttle bound on **645 of 649** development days; the 10% exchange stops fired **2,825 times** in the cap_study replay. | A throttle that's always on means the book never ran at its intended size, so every verdict measured the throttle, not the strategy. Stops that tight bleed costs. | **(2)** Register a stop/throttle study: wider ATR stops, a regime throttle (box-rate stress, BTC below its MA200) instead of an always-on one. Judge every book with and without it. |
| **Weekend fade** | Sharpe 2.77 on about 50 weekends, but grid PBO 0.60 (likely partly fitted); failed on Binance (112). Live size is **about 7% of scored size** (stress ×0.267, then the net cap). Forward-only tests `fade_cross_only` / `fade_residual` / `fade_index_hedged` (133-135) count from **Sun 2026-11-29**. | Running a 2.77 idea at 7% of its size means it can neither prove nor lose anything. | **(4)** Pre-register a **size ramp tied to the forward record**: 25% → 50% → 100% of scored size at fixed forward-weekend counts and drawdown limits. **(6)** Pair it with O2 as a veto (no fade against a move still running into dense liquidation clusters; cascades continue, C244) and with the TWAP rule (never fade into a working TWAP). |
| **bayes_band** (trend) | 0.91 over 2020-26, but **2025 at -0.53**; picked with 2026 in view. Forward +8.5% over 11 days. | — | **(6)** Couple with the V1/BTC-MA200 regime gate (coupling 2 / regime switch) as a registered trial; S3 session timing for entries. |
| **HYPE hedge** | Off live (a plain account can't hold spot HYPE). | A blocker, not a verdict. | **(3)** Revisit on the unified-account route, or hedge with the HYPE perp vs a staked-HYPE leg once the account type allows. |
| **Mainnet pilot** | Unarmed; 27 of 32 carry legs clipped to 5%, so it's an equal-weight book no record supports (S01). `pilot_twin` (139) records it forward. | — | **(5)** Make the pilot's shape match a tested book (the twin), then arm on the twin's forward record. Arming stays the owner's act. |

### B. Paper runners and forward books

| Book | Where it stands | Push-further action |
|---|---|---|
| `stack`, `stack_c`, `stack_lab`, `paper` | +2.2 to +3.5% forward over about 2 weeks; orders keep **about 75%** of the scored return (S18). | **(5)** Attack the 25% shortfall: maker-first execution, decision-time fills (server move), and no missed Mondays (S02 found a Monday whose weights never traded). |
| `stack_best` | Holds three picks that **failed their own tests** (owner's instruction). | The reverse of self-sabotage: this is self-deception. Keep it as the owner's book, labelled as such, but never let it count as evidence. |
| `stack_dyn`, `stack_combo` | The admission bar passes a zero-edge sleeve 34-40% of the time (S07). | **(2)** Tighten the admission bar so real winners stand out. That's pro-profit, not timid. |
| `rotation_calm` | -12.25% on one day (2026-11-20), **unexplained**; likely a spot-market switch or a bad price (S10). | **(5)** A data bug may be killing a sleeve: fix the identity check on `spot_markets`, restate, and restart its forward record. |
| `crypto_book` ($102.6k from $100k paper) | Ranks on HL funding, where the idea scored 0.07 (cluster 42). | **(6)** Re-rank on Binance funding (where the signal lives); register the switch. |
| 14 `pm_core` / `multi` variants, 13 `full_stack` variants | Correlated families; P0 0.3-0.5 (weak bars). | **(2)** Judge them family-wise and keep the best one or two; the rest are noise that hides real winners. |
| `copy_book` / `copy_random` (284), `whale_exit` (281) | Not started / drafted. | **(3)** Start them now: they're the HL version of M3 and the input to O2. Same vetting code for Solana wallets. |
| `macro_shadow` | Sound bar; forward -1.37%. | Leave it running. |

### C. Studies that failed: is there an inverse, a re-route or a bug?

| Study | Result | Push-further action |
|---|---|---|
| **`shock_cross` (141)** | Long the alts that held / short those that broke after a BTC shock: **t -5.51** (142 events). The breakers outperformed the holders over the next 12 h. | **(1)+(7) Invert it: "buy the breakers".** The registration's "opposite not tried" line is lifted by the owner's 2026-11-28 directive. Development was seen, so **judge only on the unopened holdout (2024-01..2026-10, 29 events) plus forward events.** Highest-value single item in this sweep. |
| **`cascade_fade` (C244)** | Fading liquidation cascades fails: "**cascades continue**". | **(1)** That's the O2 "front-run the magnet" trade: go *with* the cascade toward the next liquidation cluster, on the HL liquidation map. Register. |
| **`vol_premium` (118)** | **Sharpe 1.13, +14.6%/yr, t 3.81 vs control**, but failed on drawdown (22.3%; MC p95 50%). | **(2)+(6)** A real premium with a tail: that's the cat-bond desk. Re-register on **real Deribit data** (not the proxy), half the vol target, a long-wing hedge paid from the premium, and the ROC/regime gate. The Deribit account is on the list. |
| `hour_season` (241) | BTC and ETH drift 3-8 bp at 21-22 UTC, **under a round trip**. | **(5)** It loses only to taker cost. Re-register as **maker-only** (post-only entries and exits); folds into the S3 session desk. |
| `lead_lag` (C243) | BTC leads alts by about an hour; real before cost, negative after. | **(5)+(6)** Same cure: maker-only alt entries on a BTC move, or trade it on the venue with the lowest fees and rebates (H3 market-making). |
| `statarb_band` (295) | Development 0.82 → holdout **-2.33**; the holdout controls never ran. | A regime flip, not an inverse candidate (both regimes are short). **(5)** Fix the control bug (S20); park it. |
| `xyz_mom` (130) | Both signs of the xyz 5-day rule lose. | Closed: no inverse exists. Record it and move on (S1 tests a different clock). |
| `meme_perps` (117) | Generic carry/trend/weekend on meme perps fail. | **(6)** Re-routed: on-chain signals (M5 short-the-rot, G2, H1/H2), not generic ones. |
| `futures_delist` (140) | Earns nothing net (t -1.09). | **(6)** Re-route to H10 *spot* delistings (forced spot selling while the HL perp trades): a different counterparty. |
| `dispersion_rev` (136) | 0.12; -1.64 a day late. | Closed. |
| `index_dip` (C80) | Sharpe 0.04. | V1 ROC-reset is the slower cousin; the trend desk carries on there. |
| `capitulation` (C82) | -0.07. | Closed; superseded by "buy the breakers" (a cross-section, not a direction). |
| `event_blacklist` (128), `peak_skip` (129), `rebalance_clock` | No effect. | Closed. |
| Carry variants 105-107, 121, 123, 129, 143-146, `carry_daily` (130) | Failed must-beat on the **same-day** signal: not informative for the live form (S04). | **(2)** `carry_glide_late` (138) is the live-signal retest; let it run. |
| `absorb_low` / `absorb_gate` (209) | The registration locked the opposite. | **(7)** Lift the lock by owner directive; register the gate as a new trial with fresh data only. |

### D. Registered, but stalled on data, an account or a server (unblock list)

| Study | Blocker | Unblock |
|---|---|---|
| `cross_venue` (270), `funding_exits` (287), `venue_twins` (272) | No Bybit/OKX data | Fetch it: Bybit and OKX public archives (OKX DNS is blocked from the PC, so run from the server). Feeds H5-H7. |
| `oracle_lead` (275) | Not run | It's **O3** (oracle lag). Run it first on Pyth/HL oracle history. |
| `xyz_mm` (274), `leadlag_mm` (273), `maker_46_243` (293) | Not run | It's **H3** (real market-making). Run on the speed stack. |
| `dex_twins` (276), `outcome_basis` (285), `delist_peers` (286) | Not run / waiting | H15 cross-chain gaps and H10. Schedule on Track E. |
| `deposit_gate_premium` | Count due **2026-12-09** | Keep `gate_recorder` running; read the count on the day. |
| `index_change_flow` (idea triage #1) | Needs the dated S&P/Nasdaq-100 change list (free) | **(3)** Fetch it; it's H11. |
| `lockup_short` (296) | 0 events | **(6)** Widen the definition (all major unlocks) and feed it from G2's team-wallet tracker (M10/H9). |
| `holiday_fade` (131) | "Collecting until late 2028" | **(3)** Too slow. Register a sister trial that adds more exchange-closure calendars (HK, Korea, India, Middle East) to reach 15 events in months, not years. |
| `factor_loop` (291) | No factor scored | After V1/S2 produce factors. |
| `cap_study` (119) | Loses at every cap; holdout locked | **(2)** Superseded by the stop/throttle study (section A). |

### E. Idea mill (530 queued ideas → 98 families)

- **VENUE class (9 families, 47 entries)** was parked because it "needs another venue or a legal decision". The owner has since approved Solana/pump.fun and is opening Binance, OKX, Deribit and Polymarket accounts. **(3) Re-triage the VENUE class now:**
  - `kimchi_arb_upbit` → H13;
  - `product_yield_hedged` → R2;
  - `stable_peg` and `staked_discount` → I2 distressed;
  - `token_migration`, `binance_spot_basis`, `okx_binance_gap` → H15 and the cross-venue studies once the accounts exist;
  - `cfd_triple_swap` → needs MT5 demo trading (owner decision below).
- **REJECT (39 families)**: re-read only those rejected for *cost*. Maker-only execution or a cheaper venue may flip them, the same logic as `hour_season`.
- Point the generator at the new desks (sections 9-14C) so it stops re-proposing closed questions.

### F. Systems (runtime, risk, data, ops)

| System | Where it's holding APEX back | Push-further action |
|---|---|---|
| **Home PC as the runtime** | Offline at night (critical): missed fills and late Monday trades. | **Tokyo server for HL; Frankfurt/Amsterdam/NY for the Solana desks.** The single biggest execution fix. |
| **Execution / OMS** | 25% implementation shortfall; fills 6-26 h late. | Maker-first by default, decision-time scheduling, retry/reconcile already built: wire it to the server clock. |
| **Rust core** (`apex-core`) | Built; not on the hot path. | Make it the speed stack's engine (gRPC parse → shield → sign → Jito bundle). |
| **Kill switch / phone control** (audit A9) | Not on the phone yet. | Ship it before any desk goes micro-live. A fast kill switch is what lets everything else run bigger. |
| **Risk limits** | Flat drawdown stops (25%/8%, 10%/3%) and an always-on throttle. | Replace with regime-aware risk (box-rate stress, BTC MA200, liquidation-map heat), registered as a study. |
| **Capital** | Idle cash earns nothing; the carry runs on own capital only. | **R1-R3:** lend idle cash at the best rate; finance passed sleeves cheaply. |
| **MT5** | Was read-only. | **Decided 2026-11-28:** **demo** trading allowed so ROC-reset on indices/metals/FX, the Session desk and `cfd_triple_swap` can build a forward record. Live stays off. |
| **Testnet** | Lists no builder markets, so the fade's legs are paper. | Expected; the forward fade trials (133-135) carry the evidence. |
| **Data recorders** | Bybit/OKX missing; no on-chain recorders yet. | Server-side recorders for Bybit/OKX, Solana gRPC, EVM lending events, Deribit options, Polymarket/Kalshi, Landsat. |
| **Idea generator** | 56% of its output re-proposes settled questions. | Feed it HL_EDGE's closed list and this file's desk map. |
| **llm_desk / committee** | Off by default, no route to orders. | Keep it that way until a call record beats random. Fine as is. |

### Top 10 from the sweep (ranked by expected profit per hour of work)

1. **Start `carry_sameday` (switch live on the owner's go once its coverage gate passes) + move the runtime to the server.** This recovers the carry edge lost to lag and late fills.
2. **Register "buy the breakers"** (inverse of 141); judge on the unopened holdout plus forward events.
3. **Weekend fade size ramp** from 7% toward 100%, tied to the forward record from 2026-11-29.
4. **`vol_premium` on real Deribit data** with a wing hedge and the regime gate.
5. **Stop/throttle study**: free the books from a throttle that bound 99% of days.
6. **Cascade-follow** (inverse of C244) on the HL liquidation map (O2).
7. **Maker-only re-runs** of `hour_season`, `lead_lag` and the cost-rejected idea families.
8. **Unblock Bybit/OKX data** → `cross_venue`, `funding_exits`, H5-H7.
9. **Re-triage the VENUE ideas** now the accounts are being opened.
10. **Fix `rotation_calm`'s data bug** and the S20 control bug, so no sleeve is killed by plumbing.

**Owner decisions, recorded 2026-11-28** (the owner said "whatever is best"; these are the settings chosen):

1. **Locks lifted.** "Buy the breakers" (the inverse of 141) and the `absorb_gate` opposite (209) may be registered.
   - Because development data for 141 has been seen, the inverse is judged **only** on 141's unopened holdout (2024-01..2026-10, 29 events) plus forward events from the day it's switched on.
   - The same rule applies to 209: fresh data only.
2. **MT5: demo trading allowed**, on an IC Markets demo account, for:
   - V1 ROC-reset (indices, metals, FX);
   - the Session desk (S1-S3 where MT5 applies);
   - `cfd_triple_swap`.

   **Live MT5 stays read-only.** Any live MT5 order needs a separate owner go.
3. **Weekend fade size ramp** (the share of the fade's *scored* size; the forward count uses `fade_forward`, starting Sun 2026-11-29):

   | Step | Size | Gate to step up | Step down if |
   |---|---|---|---|
   | 0 (today) | 7% (as running) | Switch to step 1 now | — |
   | 1 | **25%** | 6 traded forward weekends, cumulative net P&L > 0, and no single weekend worse than -2% of sleeve capital at scored size | Two weekends in a row below -2%, or drawdown > 10% of sleeve capital → back to step 0 |
   | 2 | **50%** | 12 traded forward weekends, the `xyz_shadow` bar (Sharpe > 0.5, total > 0), drawdown < 10% | Same → back to step 1 |
   | 3 | **100%** | Holds while the step-2 conditions stay true on a rolling 12-weekend window | Same → back to step 2 |

   - This applies to the testnet and paper books now, and to the mainnet pilot's fade legs once the owner arms it (arming stays his act).
   - The ramp is a sizing rule on a sleeve that's already running. The fade's signal is unchanged.
4. **Server move**: approved in principle (Tokyo for HL; Frankfurt, Amsterdam or NY for the Solana desks). The owner opens the accounts.

---

## 15. Build order for the builder agents (run tracks A-F in parallel)

**Track 0 (code owner, first thing when the PC is back):**
1. Install this file as `docs/APEX_MASTER_STRATEGY.md`, and point `AGENTS.md` and `CLAUDE.md` at it.
2. Re-run the 14C sweep against the live repo (work merged since 2026-11-21).
3. Switch the weekend fade to step 1 of its ramp.
4. Hand out tracks A-F.

**Track A: HL / multi-venue (data on the PC):**
1. `roc_reset` (V1): registration → code → three runs.
2. `weather_markets` recorder (I2): Polymarket and Kalshi public APIs plus archived NOAA/ECMWF forecasts.
3. TWAP-follow and depeg-with-redemption registrations (I2).

**Track B: Meme Desk (owner signs up for Helius/Triton and the server):**
1. `meme_recorder` (gRPC launch feed) + deployer reputation DB + `meme_shield`.
2. Solana/Jito execution adapter (simulation and shadow mode first).
3. M1 sniper → shadow.
4. M3 wallet ranker + copy → shadow.
5. M4 graduation → shadow.
6. M2 latency test.
7. M5 on HL.
8. Report shadow results to the owner, and request the micro-live go per module.
9. M7 multi-launchpad and M8 CEX-listing sniper on the same stack.
10. M9 KOL wallets, M10 unlock shorts.

**Track C: Liquidation & Oracle + Rate desks (shares Track B's speed stack):**
1. R1 USD rate map recorder (SPX box via IBKR data, Deribit box, Aave/Morpho/Kamino, funding, basis), with a live table on the Control Center.
2. O1 liquidator bots (Solana first, then EVM), with flash loans, shadow then micro-live.
3. O2 HL liquidation map → two registered trials.
4. O3 oracle-lag measurement per feed and protocol.
5. O4 manipulation radar (alerts, plus the APEX self-defence rule live immediately).
6. R2 rate arbitrage registration and paper; R3 financing for any sleeve that has passed.

**Track D: Ground-Truth + Session desks (research, data mostly free):**
1. S3 crypto session decomposition on data we hold (fastest result).
2. S1 HL xyz overnight test; S2 cross-sectional tug of war.
3. G2 on-chain thermal camera: unlock and team-wallet tracker first, then mints, miners and protocol revenue.
4. G1 data-center site registry + Landsat/ECOSTRESS thermal pipeline (Google Earth Engine), G3 grid and permits.

**Track E: the Detective File (section 14B):**
1. H1 wash-volume radar and H2 bundler tracker (extend `meme_recorder` and the reputation DB).
2. H5-H8 funding loops (data mostly held: funding history on the PC, plus Bybit/OKX once fetched).
3. H9-H13 flow calendar (TGEs, unlocks, delistings, rebalances, expiries) as one event recorder.
4. H14 backrun and H15 cross-chain on the speed stack.
5. H3 market-making and H4 own-venue: a feasibility note to the owner (capital, staking, risk) before any build.

**Track F: the full-app sweep (section 14C), the top 10 in order:**
1. `carry_sameday` forward record → live switch on the owner's go; move the runtime to the server.
2. Register "buy the breakers" (holdout plus forward only).
3. Weekend fade size ramp from 2026-11-29.
4. `vol_premium` on real Deribit data, with a wing hedge and the regime gate.
5. Stop/throttle study.
6. Cascade-follow on the HL liquidation map.
7. Maker-only re-runs (`hour_season`, `lead_lag`, cost-rejected families).
8. Bybit/OKX data → `cross_venue`, `funding_exits`.
9. Re-triage the VENUE ideas.
10. Fix the `rotation_calm` and S20 bugs.

**Then:** the couplings in sections 8 and 14 for anything that fails alone.

Each step: its own branch, tests, a handoff entry in `docs/AGENT_HANDOFF.md`, review by the code owner, and the operating stance at the top of this file.

### Accounts and infrastructure checklist (the owner opens these; agents build against them)
| Need | For | Status |
|---|---|---|
| Server: Tokyo | HL runtime, carry fills, recorders | To open |
| Server: Frankfurt, Amsterdam or NY | Solana speed stack (Meme, Liquidation, H14) | To open |
| Helius or Triton (gRPC) | Solana launch feed, shield, liquidators | To open |
| Jito block-engine access | Bundles (M1-M10, O1, H14) | To set up |
| EVM RPC (Alchemy or QuickNode) | EVM liquidators, lending events | To open |
| Capped hot wallets (meme; liquidations) | Micro-live only | **Owner creates and funds** |
| Deribit | Crypto box (R1-R2), `vol_premium`, expiry pins | To open |
| Interactive Brokers | SPX box, US stock data | To open |
| Binance, OKX, Bybit | Cross-venue studies, H5-H7, H10, VENUE ideas | To open |
| Polymarket; Kalshi (needs a US entity) | Weather desk, H16 | To open / check |
| IC Markets MT5 demo | V1 and Session desk on MT5 | To open |
| Google Earth Engine / USGS | G1 thermal | Free sign-up |
| Telegram bot | Alerts, phone kill switch | To set up |

---

## Sources
- NY Fed, Liberty Street Economics: box rate vs Treasuries, 1996-2023.
- Cboe SPX Box Spreads page and whitepaper: box rates vs T-bills and broker margin rates.
- Bloomberg, The Block, Decrypt, TRM Labs (May 2025): Eisenberg's Mango Markets convictions vacated.
- Lou, Polk and Skouras (2019), "A tug of war: overnight versus intraday expected returns", *Journal of Financial Economics* 134(1), 192-213.
- US DOJ (District of Massachusetts), Reuters, The Block, Decrypt (June 2025): Gotbit sentencing for wash trading (Operation Token Mirrors).
- The video frames themselves (OCR'd), for each clip's claims.
- APEX repo (master d8cb627, 2026-11-21): `docs/HL_EDGE.md`, `docs/audit/STRATEGY_TABLE.md`, `docs/IDEA_TRIAGE.md`, `docs/pending/`. These are the figures in section 14C.
