# Testnet tracking and order-gate completion

The interrupted review found recorded testnet failures and skips, rather than
missing reconstructed journal positions. Its local snapshot reported minimum
order and empty-book failures; those historical counts are diagnostic observations,
not validated performance evidence or a current account reconciliation.

The completed local changes:

- Opening-order minimums use rounded quantity and the slippage-adjusted sent
  limit. Below-minimum resizes are logged as skips before an owned ID is written.
  Full reduce-only closes retain the venue's minimum-value exception.
- The gap report waits for two hourly marks, restricts fees/slippage and execution
  counts to the journal window, and displays minimum/no-book rejections and skips.
  Old fills remain available when reconstructing positions at the window start.
- Testnet URL checks require the exact HTTPS API origin instead of a substring.
- The pre-trade gate reserves all child submissions before execution. Daily and
  cycle caps count slices, while size/target checks apply to the whole parent.
  Reductions can exceed count caps. Counters with missing fields, invalid values
  or future dates stop new risk. Failed ticket/counter persistence also stops new
  risk, and the executor preserves the original reduction-first plan order.

All checks here use mock exchanges and temporary state. No orders, account
changes, process restarts or deployment occurred. The attribution remains a
model: funding, spot legs, within-hour fills, missing prices and other unexplained
effects remain visible in the residual/unpriced fields. Its output is not proof
that testnet performance matches the paper book.
