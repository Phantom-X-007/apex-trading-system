# Mainnet HYPE spot leg (design note, 2026-11-26)

The route: hold spot HYPE on Hyperliquid and short the same amount of the HYPE perp, collecting funding on the short
(`docs/research/PRODUCTION_PLAN.md` §2 #1). Until now `apex/live/mainnet.py` had no spot leg (`NoSpot`): "hedge: off".
This note covers what the loop holds, what must always be true, and what happens when something breaks. It was written
before the code, as GROUND_TRUTH §0.3 requires.

The design reuses the hedge ordering that `hl_core_exec.cycle` already runs on paper and testnet:
1. buy the spot that is missing;
2. short the perp up to the spot actually held;
3. sell spot only once the short allows it.

The new parts are:
- `mainnet.MainnetSpot`: the spot leg, running through the mainnet venue's own guards;
- a sizing rule for an account where spot HYPE is not collateral;
- a hedge-coin cap measured net of spot.

## 1. Account mode: unified account

**Unified account.** HL docs (*Trading › Account abstraction modes*, read 2026-11-26) say a unified account has a
"single balance for each asset. This balance collateralizes all cross margin positions in that asset and is unified with
spot balance in that asset". They also say the "USDC balance is the single source for validator-operated perps, XYZ perps,
and spot trading against USDC". This is the mode chosen, because:
- The spot buy and the short's margin draw on the same USDC, so no transfer is ever needed. The loop's signer can only send
  `order` and `cancelByCloid` (`mainnet.ALLOWED_ACTIONS`), so it could never move USDC itself.
- The pilot already requires this mode for builder markets (mainnet.py:87-107).
- Its equity reading (spot USDC; perp `accountValue` is only the margin posted from it) was measured on the testnet
  account on 2026-11-17 (mainnet.py:605-610). That reading is unchanged here.

**Standard ("default" / "disabled") is rejected.** It keeps "separate perp and spot balances". The owner would have to
split USDC between them by hand (`usdClassTransfer`, which the loop cannot sign) and split it again as the legs move: a
rally costs the short in the perp wallet while the spot's gain sits in the spot wallet. That is a liquidation path the
loop cannot repair. Standard mode also keeps the builder dex on its own balance.

**Portfolio margin is not built for.** It is the only mode where spot HYPE backs the short (HL docs: HYPE LTV 0.65), and
the research figure of ~$29–31/day per $100k assumes it (D_core_neutral_strategies.md §2: "~100% notional capital
efficiency"). It is not used because:
- `mainnet.MODES_OK` refuses it as not measured.
- The docs say that, under it, users "should not expect a deterministic liquidation sequence".
- A backstop liquidator takes over with "no market liquidation phase".
- The account "will fall back to non-portfolio margin behavior when caps are hit".

Moving to portfolio margin is a later, separately measured step.

**What the unified choice costs.** Spot HYPE is not collateral under it: the docs list HYPE as collateral only under
portfolio margin, and the fake exchange models it that way. So the sleeve ties up its whole notional in spot, plus the
short's margin, all from USDC. Per $100k of the book, the sleeve carries `hedge_share × $100k` of hedge. At the 10.95 %/yr
funding floor, that pays about `hedge_share × $30/day`, before ~23 bp of round-trip taker fees.

## 2. Sizing (the cap's share)

| Quantity | Rule |
|---|---|
| Book equity `E` | `min(spot USDC + sleeve spot HYPE × HYPE mid, cap)`. The sleeve's HYPE is counted inside the cap, never on top of it (`MainnetVenue.account`). |
| Sleeve target | `hedge_share × E`, from `state/mainnet/config.json` `hedge_share`. Valid values: (0, `HEDGE_SHARE_MAX` = 0.5]. A missing, invalid or zero value means 0 (unwind). |
| Spot buy per pass | The least of: (a) target − held; (b) margin room; (c) free USDC (total − hold); (d) `HEDGE_BUY_MAX_USD` = $50k (`hl_core_exec.SLICE_USD`, one IOC sweep inside the cost assumption). |
| Margin room | `(HEDGE_BUILD_MARGIN × U − used) / (HEDGE_BUILD_MARGIN + 1/L)`, so that after the buy and its short, real margin use is at most `HEDGE_BUILD_MARGIN` = 0.50 of spot USDC. That leaves 30 points under `MARGIN_MAX` 0.80 for the rest of the book and for a HYPE rally against the short. `L` is the account's HYPE leverage (`activeAssetData`), or 1× when it cannot be read: the most margin and the smallest buy. |
| Short | `min(target share, spot held)` (`hl_core_exec.perp_targets`). It can never exceed the spot. |
| Coin cap (5 %) and gross (2×) | Judged on HYPE **net of the spot**. "Now" nets against the spot held; the target nets against the spot the pass will leave, `min(held, target)`, because any spot above the target is sold once the short allows. So an unwind is not clipped as if the spot were staying. The hedged pair is delta-neutral and does not use up the book's per-coin or gross limits. The carry book's own HYPE leg stays capped at 5 % net. |

## 3. States

Each pass re-reads the account and works the state out from it. Nothing about the sleeve's state is kept between passes
that could drift from the exchange. The one exception is the baseline in section 5.

Notation:
- `s` = the sleeve's spot HYPE;
- `h` = the hedge's part of the HYPE short (the short beyond what the carry book itself wants);
- `T` = the target quantity;
- band = `max(MIN_ORDER_USD, BAND × E) / px`.

| State | Condition | What the pass does |
|---|---|---|
| `flat` | `s` and `h` both under the band | Buys toward `T` if the target is above zero |
| `building` | `T − s` > band, or `s − h` > band | Buys the missing spot (sized as in §2), then shorts up to the spot held |
| `held` | `s ≈ T` and `h ≈ s`, within the band | Nothing |
| `unwinding` | `s − T` > band (share lowered or set to 0, FLATTEN, a trip, a +25 % HYPE move) | Cuts the short first (reduce-only), then sells spot only down to the short left |
| `naked` | `h − s` > band | Never produced by the rules. It is journalled loudly, and the next pass cuts the short to the spot |

**When a pass runs.** Each hourly full pass checks the sleeve (`stack_exec.hedge_due`). It trades at once, instead of
waiting for the day's scheduled pass, when either:
- the spot is more than `HEDGE_DUE_FRAC` (10 %) of the target away from it: above it, or below it with a buy affordable.
  This covers a build over several passes, a new share and an unwind;
- HYPE net of the spot is past the coin cap: an exchange stop took the short, or a leg did not fill.

Limits passes (every 5 minutes) do not build.

Transitions inside one pass, in this order:
1. Read the account (spot USDC, spot HYPE, positions: one snapshot).
2. Spot buy (IOC).
3. Re-read the account.
4. Perp orders: reductions first, then the hedge short as the first opening, then the other openings.
5. Spot sale, if due.
6. Journal `hedge` = {state, spot, short, target}.

## 4. Invariants

- **I1 No naked short.** After every order, `h ≤ s`. There are three guards:
  - `perp_targets` caps the short at the spot re-read after the buy.
  - The spot sale only follows the short (`excess = s − max(T, h_left)`).
  - `MainnetVenue.submit` refuses any HYPE perp sell that would take the short past `s + MAX_COIN × E / px`. That
    allowance is the carry book's own 5 %.
- **I2 Band.** After a pass that filled, `|s − h|` is within the band. Otherwise `hedge_gap` is journalled, an alert goes
  out at ≥ 1 % of equity (`HEDGE_GAP_ALERT`), the pass does not count as having done its job, and the next hour tries again.
- **I3 The spot buy is sized from spot USDC**, as in §2. It is never sized from equity alone.
- **I4 Reductions are never blocked.**
  - HALT, close-only and partial-read passes refuse spot *buys* only.
  - FLATTEN and trips close the short and then sell the spot.
  - With no HYPE price, nothing is sold. The pass holds, as it does today.
- **I5 Idempotency.**
  - Spot orders go out under `order_cloid(_cloid(cycle, "HYPE", "spot-buy" | "spot-sell"))`, which carries this
    machine's tag.
  - Each id is appended to `state/mainnet/sent_cloids.jsonl` (the in-flight record) before it is sent.
  - An id already in that file is never sent again ("lookup first, never blindly resend").
  - What the sleeve holds is always re-read from the exchange, never inferred.
- **I6 The default is unchanged.**
  - With `oms_switches.MAINNET_SPOT_HEDGE` absent or False, the leg is `NoSpot` and the run's keyword arguments are as before.
  - Nothing new is read or journalled.
  - `NoSpot` is hardened: it holds nothing and refuses every trade. Before, it inherited `PaperSpot.trade`, so a
    hand-set `"hedge": true` could have shorted against paper spot. `run_kwargs` now always passes `hedge=False` to the
    portfolio-margin model.

## 5. The owner's own HYPE

The spot balance is shared with anything else on the account. When the sleeve first runs, it records the account's spot
HYPE in `state/mainnet/book/hedge.json` as `outside`. From then on:
- the sleeve's spot is `max(0, balance − outside)`;
- the owner's HYPE is never valued in the book, shorted against or sold.

If that file is lost while the sleeve holds spot, it is recorded again at the current balance. The sleeve then reads 0, its
short is cut, and the spot stays as a plain long. That is the safe side, and the hedge-gap note says so. The owner may
delete `hedge.json` only while the sleeve is `flat`. With `KEY_GUARD` on, hand fills are flagged as foreign.

## 6. Failure modes

| Failure | What happens |
|---|---|
| **Legging**: spot filled, short not (refused, no IOC fill, crash) | State `building`: a plain long, never a naked short. HEDGE GAP is noted. The next pass shorts against the re-read spot. The hedge short is the first opening of a pass (`Executioner` puts `venue.first_open` first among openings), so the rest of the book cannot take its margin first. The reverse (short filled, spot not) cannot happen: the short is sized to spot already held. |
| **Disconnect mid-build** | The spot order's answer is lost, so its in-flight record stays open. Reconcile (`reconcile.mainnet_readiness`) asks `orderStatus` by id. The pass re-reads the balance. If that re-read fails, the leg reports the lower bound (the spot before the buy), so the short does not grow. The id is never sent again. |
| **Partial fills** | A spot IOC part-fill leads to a short sized to what arrived. A short part-fill leaves `s > h` (`building`), finished next pass. An unwind whose short close part-fills sells only `s − h_left`. |
| **Stale book** | The buy is priced from a fresh HYPE mid read just before it. It is refused if that mid is over 100 bp (`PRICE_BAND_BP`) from the decision mid. IOC within 0.5 % gives no fill rather than a bad fill (that is legging, above). The perp leg re-reads mids per order when `FRESH_MID` is on, which is recommended with the sleeve. The spot is priced off the perp mid, as `TestnetSpot` does (basis ~2 bp, D §2.3). |
| **Spot balance read fails** | At pass start: in a unified account the spot read is required (`account_read`; `PARTIAL_ACCOUNT_READ` keeps it so), so the account is unreadable, the pass holds (soft item) and no short is placed. After a trade: the lower bound applies (buy: spot before the buy; sale: spot before the sale minus the quantity sent). |
| **Exchange stop on the perp** (`exch_stops` on) | A reduce-only stop rests 20 % from the mid on the whole HYPE perp. If it fills, the short is gone and the spot is a plain long (`building`). The next hourly full pass sees HYPE past the coin cap net of its spot (`hedge_due`) and shorts again up to the spot. With `exch_stop_by_weight`, the hedge short's large weight would put its stop at the 10 % floor, so keep that off while the sleeve runs. |
| **No HYPE price** | The pass holds (existing rule). `limit_equity` raises rather than value the sleeve at 0, so the account check is skipped, not tripped by a false low. |
| **A rally against the short** | The +25 % "HYPE moved" resize (`RESIZE_MOVE`) cuts the short back to the share and sells the excess spot. `liq_watch` warns within 20 % of liquidation. The stop above, if on, acts first. |
| **Cap-mismatch close-only pass** | The signer refuses any order without `r: true`, so spot sales do not go. The spot stays a plain long until the owner's FLATTEN pass runs. |
| **A second loop on the account** | Spot fills carry this machine's id. The foreign-fill check treats them like perp fills. |
| **Soft day-loss block** (order gate, 1.5 % on the day) | The gate holds new perp risk. The spot buy happens before the gate, and its short counts as a reduction (spot plus perp moves nearer flat). So a hedged pair can still be built that day. This is the same order `hl_core_exec.cycle` keeps on the testnet. The hard 3 % day stop flattens both legs. |

## 7. Not done here (owner or later)

- **The switch.** Add `MAINNET_SPOT_HEDGE = False` to the protected `apex/live/oms_switches.py`, then set it to True when
  ready. The code reads it with `getattr(..., False)`, so it is off until the owner adds it.
- **The share.** `hedge_share` is set by hand in `state/mainnet/config.json`. `set_config` and the app cannot set it, and
  it is not bound into the ARMED record.
- **Equity in other readers.** `apex/fund/ledger_recon.py`, the app (`app/trading.py`) and readiness's `within_cap` all read
  unified equity as spot USDC only (Lane A, or not on the order path; not changed here). While the sleeve holds HYPE, their
  equity line reads low by the sleeve's value. The loop's own limits (`MainnetVenue.account`, `limit_equity`) include it.
- **Quantities.** The sleeve's quantity is taken from the venue's decimal strings with `Decimal` (`balance − outside`), so a
  whole sale leaves no dust. Sizing stays in floats rounded by the venue's own precision (`amount_to_precision`,
  GROUND_TRUTH 0.2), as on the rest of the mainnet path.
- **Portfolio margin.**
