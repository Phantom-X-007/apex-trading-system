# Wave 21-B Meme Desk pre-registration

Status is pending registry review. This branch covers fixture replay. The first
forward research run requires registration in HL_EDGE, recorded public inputs,
and the actual fee, depth and landing observations described below.

## Clock and data contract

Each tape belongs to a venue, chain and canonical instrument. The adapter maps
public events to a decision watermark in that instrument's chain. Each record
has a source slot, UTC epoch milliseconds, and a within-timestamp sequence.
A separate availability stamp represents recorder receipt. Decisions reject
either stamp beyond their watermark, including later events in the same slot.
A raw tape is cut at the watermark before strict snapshot validation. Chain
slots on different networks are never used to estimate a cross-chain delay.

Record launch identity, mint and deployer, source signature or log ID, venue,
supply, curve custody and authorities, metadata quality and socials. Record the
first 120 seconds of trades and transfers, plus subsequent market, holder,
migration and risk updates needed for exits. Keep historical launches, funding
links, point-in-time factory identities, executable quote/depth and dated fee
observations. Record the producer's clock and map normalized identities across
chains only where source evidence supports the mapping. Missing history is
different from an observed empty history. Mark a complete launch observation
only after the required inputs have arrived.

The recorder accepts decoded, normalized public records from the upstream
feed, writes one canonical JSON object per line and preserves input and score
types for replay. Decimal values round-trip losslessly. A single process owns
each append stream. A partial or malformed line is an input error. Quote
prices are SOL equivalents per token at the supplied causal conversion rate.
Record executable bid/ask and available quantities, discrete lot size, an
observed minimum Jito tip where applicable, priority and venue fees, and
directional curve impact beyond the quoted touch. For perp trades, include
signed, timestamped funding cashflows where applicable. Unrelated EVM and
Solana slots are never compared for matching.

## Fixed signals

- Shield measures fractions against minted supply. The event windows are
  inclusive in milliseconds for deployer self-buy (1,000), hand-off (120,000)
  and early creator sell (60,000). Sniper slots are launch through launch + 2.
  Use the strict greater-than thresholds for 10% bundle and sniper share,
  20% self-buy, 25% hand-off, 30% holder and cluster shares, and 15x FDV to
  real liquidity. Also flag a non-deployer same-slot buy per section 2.
  Exclude desk fills from the bundle test and pool/burn holders from
  concentration. Use a three-hop funding graph and a rolling 30-day factory
  launch count (at least 20). Social timing contributes evidence only.
- M1/M7 require safe metadata, socials, earlier survival/graduation and
  creator allocation below 8%. Target slot 0 or 1 using observed tip floors
  and the capped adaptive tip. Base snipe size is configurable at 0.2?0.5 SOL.
  Sell half the original position at 2x. Exit on 35% peak drawdown, a creator
  or top-five sell, a Shield exit, or age of ten minutes without graduation.
  Clean same-slot M3 confluence doubles size subject to the same risk caps.
- M2 requires a known factory and bundled buys in slot 0. Enable only with
  observed median exit latency strictly below median factory dump latency.
  Exit starting in slot +1 with target window through +3. Persistent factory
  and bundle facts are the entry premise. New Shield risks remain actionable.
  A failing latency comparison emits an inverse identity blacklist.
- M3 and M9 rank 30/90-day closed trades at the configured measured lag.
  Every sample must reflect that lag, with positive aggregate net P&L in both
  windows. Rank by net P&L, win rate and shorter hold time. Refresh M3 weekly.
  Remove factory and bundler wallets at both ranking and decision time.
  Require an observable same-slot buy. M9 uses a previously vetted KOL and
  can copy before a public call. Both exit on copied-wallet selling or M1 rules.
- M4 enters on a same-slot PumpSwap/Raydium migration with Shield clearance,
  top-ten share below 30% and no flagged cluster. Trail by 35% and exit at
  30 minutes. The first five minutes remain subject to protective exits.
- M5 requires an observable HL perp with whale distribution, rising top-ten
  above 35%, team-to-CEX flow and FDV/liquidity over 15x. Use a 5% adverse
  price stop and a caller-supplied delta multiplier for paper sizing.
- M8 accepts a public Binance, Upbit, Coinbase, Bybit or OKX announcement
  within a five-second receipt-to-decision window and closes into the announced
  opening. M10 requires a publicly scheduled unlock of at least 1% within
  24 hours, recorded team/VC exchange flow and an executable HL perp.
- H1 uses two adjacent nonoverlapping tape windows. Flag volume per trader at
  10 SOL equivalent, reciprocal wallet transfers, at least half of distinct
  buyers sharing a funder, rising notional with non-increasing holders, and
  at least three repeated whole-SOL amounts. Three flags or a confirmed
  busted-market-maker tag blacklist the spot entry. Short if independently
  observed wash cessation or enforcement is present and an HL perp exists.
- H2 sums the remaining holdings of identified bundled wallets and compares
  with minted supply. A remaining share above 10%, alongside a public,
  point-in-time estimated exit window within 60 seconds, flags an HL short.
  Cover as the overhang clears or the projected window ends.

## Shadow measurement

The strategy and random-clean-launch control receive the same decision batch.
Sample controls reproducibly from other clean candidates at the same venue
and launch age, with the same intent-to-fill time, size and exit ladder.
Report unmatched controls separately. Eligible paper quotes arrive after the
entry decision and within its slot and time limits. Reject entries with
insufficient rounded depth. Exit at executable bid/ask and carry residual
quantity if depth is insufficient. Long P&L is exit proceeds less entry cost,
short P&L reverses that difference, and both subtract per-fill tip, priority,
venue and curve costs and add signed posted funding. Count completed positions
for consecutive losses. Apply caps on concurrent open/pending positions and
daily realized losses plus reserved exposure, in UTC. Module kill rule
(amended W62, 2026-12-04; was a five-losses-in-a-row latch for the whole run,
which at a 35% win rate kills a module performing as expected with probability
0.995 over 100 trades): a one-sided CUSUM per module on net P&L per trade over
stake, S = max(0, S - (x - mu)/sd - 0.22), alarm at S >= 9.3, calibrated for at
most 5% false kills over 100 trades at the design target (35% win at +1.0x,
65% loss at -0.4x: mu +0.09, sd 0.668) and a median of 35 trades at -0.20 a
trade. An alarm blocks that module's new entries for one day and leaves exits
active; the daily loss cap is unchanged. Each module replaces the provisional
design target with its own registered mu and sd before its forward shadow
(`apex/meme_desk/kill_rule.py`).

Use a 3?5 day forward shadow after registration. Report gross/net, matched
control net, fill/miss rates, observed M2 median latency, realized drawdown,
and cost sensitivity. Use chronological purged walk-forward and replay with
perturbed future suffixes. Use 1,000 recorded mints for the calibration target
and measure 24-hour death rates by score band. Report tests on synthetic
KIMCHI, V2 and LIBRA fixtures as correctness checks. Before considering
promotion, require positive net outperformance versus the matched control
within the desk's loss limits and review DSR/PBO per Ground Truth. Market
validity, latency targets and promotion remain pending forward measurement.

## Replay entry point

Build a `ShieldSnapshot` from each instrument's normalized tape with
`snapshot_at`. Attach executable quotes and any externally derived strategy
signals to each `MarketTick`. Group ticks by receipt millisecond in
`ReplayBatch` and append them with `Recorder.append`. The runner derives
M1/M2/M7 from the launch ticks. Use `Recorder.record_snapshot` to persist
the raw snapshot and its Shield score together.

```python
from apex.meme_desk.recorder import Recorder
from apex.meme_desk.shadow_runner import replay

runner = replay(Recorder("meme_desk.jsonl").batches())
print(runner.summary())
```

A paired control requires a clean launch in the same decision batch and
venue at the same slot age, with an executable quote at the same receipt
delay and slot offset as the strategy fill. Unmatched launches are reported
outside the paired comparison. Realized totals include transaction costs on
positions still open at the end of the tape. Review open positions and
unmatched counts before interpreting the paired totals.

The input boundary is decoded provider data. Normalize instrument identities,
filter unrelated funding hubs, and label pool addresses and burn accounts in
the producer. Forward collection needs those feeds, venue cost
observations and owner registration. Fixtures exercise the complete paper
lifecycle using synthetic observations.

## Implementation handoff

- Scope covers this registration, `apex/meme_shield.py`, the five modules
  under `apex/meme_desk/`, and `tests/test_meme_shield_and_desk.py`.
- PowerShell with `PYTHONMALLOC=malloc` and `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`
  ran `python -X specialize=0 -m pytest --assert=plain -q --basetemp .pytest_tmp_w21b tests/test_meme_shield_and_desk.py tests/test_lane_guard.py tests/test_live_reachability.py`
  with **158 passed**, including 136 Meme Desk cases.
- `python -X specialize=0 -m apex.security_audit --root .` passed all seven
  checks with zero violations.
- A local synthetic in-memory sample of 250 fast-gate evaluations using
  43 funding links and 900 prior launches measured 3.88 ms median and
  4.30 ms p95. Feed-to-decision and landing latency need forward data.
- The desk ships disarmed. The open approval for forward research is the
  registry update. Any eventual micro-live stage needs the owner go.
