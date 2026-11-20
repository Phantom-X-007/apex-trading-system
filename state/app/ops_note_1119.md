
## Operations, 2026-11-19 afternoon (owner's go; no trial)

The owner: "try other and different ways to close the stuck positions and make sure positions don't get stuck even after the PC is
offline". Three changes, each behind a file the owner's go put in place, and two small fixes found in a review for determinism.

- **SWEEP_SPLIT** (`state/testnet/SWEEP_SPLIT`, `stack_testnet.sweep_split`). A market the paper shadow carries could still hold a real
  position on the account, left there when its close found no book (MON, PAXG, FARTCOIN, $11,900 on 2026-11-19). Every order of such a
  market went to the shadow, so nothing ever closed the account's part. Each trading pass now sends one reduce-only close of that part to
  the account, through the same checks, book band and stuck escalation as any whole close; what it closes is opened on the shadow at the
  next pass (HANDOFF "split"), so the strategy's position is unchanged and is carried by one book. Dust and the HYPE hedge are never swept.
  Tests: tests/test_testnet_handoff.py (off without the file; closes and hands over with it; never a real leg or dust).
- **EXCH_STOPS on the testnet** (`state/testnet/EXCH_STOPS`): the rehearsal of the protective stops that rest on Hyperliquid itself, 20 %
  from the mid, reduce-only, one per position (apex/live/exch_stops.py, built 2026-11-17). They work with the PC off. Mainnet's
  `exch_stops` is set true in state/mainnet/config.json, which acts only once the owner arms it. These bound a disaster on one leg;
  they are not a take-profit (section 105 tests that question).
- **The stuck whole closes** (CC, GRASS, MORPHO, RUNE, WLFI) keep the owner's 3/4/5 % escalation of 2026-11-18. Their nearest offers sat
  3.5 to 4.3 % from the testnet mid on 2026-11-19 13:00, so the 4 and 5 % steps reach most of them.
- **Determinism.** Four places built a dict or a sum by iterating a set (hl_core_exec's reductions-only targets, risk.review's turnover,
  stack_exec.sleeves_moved, dynamic's input ages), so their key order, and the order orders were built in, followed Python's hash seed.
  Each now iterates sorted keys; no value changes. tests/test_determinism.py runs two passes of the testnet copy on the stand-in exchange in
  two interpreters with different hash seeds and requires the same orders in the same sequence.
- **xyz_mm's per-market table** read the locked third with the development days; it now reads development days only (section 102).
