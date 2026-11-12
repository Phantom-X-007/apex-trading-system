# Order recovery control review

Scope: offline review of `apex/live/stack_testnet.py` ownership journaling and
`Executioner` recovery from actual positions. No broker connections, live state
writes, order submissions, runner changes or operational approvals were used.

## Reproduced before fixes

Command: `python -m pytest -q tests/test_order_recovery_controls.py`

Initial result: **6 passed, 2 failed**, 0.46 seconds of pytest runtime.
After adding the inclusive-boundary and account-read race cases, the same command
produced **7 passed, 3 failed**, 0.45 seconds. The additional failing case uses
two distinct fills at the same timestamp, so advancing the query to timestamp
plus one would lose the second fill.

1. `test_checkpoint_does_not_adopt_foreign_activity_since_startup`: account starts
   empty and passes ownership checks; another actor adds BTC during the cycle.
   `save_owned` accepted BTC as its own without an owned fill. The regression
   requires refusal and no ownership snapshot publication.
2. `test_checkpoint_replay_excludes_fill_already_in_account_snapshot`: a checkpoint
   timestamp of 1000 ms precedes its account read, which includes an owned fill at
   1001 ms. Another owned fill occurs at 1010 ms before a crash. Recovery replays
   both fills over the saved BTC=1 snapshot, expects BTC=3, and refuses the actual
   BTC=2. Moving the timestamp after the account read would introduce the opposite
   race, with a fill omitted from both the snapshot and replay.

## Controls with direct test evidence

- The client order ID is persisted before the mock exchange can accept the order.
- A partial fill followed by a timeout is recovered from ownership plus exchange
  fills, without a second submission.
- A process crash after partial acceptance but before the local fill log is
  recovered without depending on that log.
- The next distinct cycle sizes only the remainder from actual positions.
- An ownership persistence failure results in zero exchange submissions.
- A foreign client ID cannot explain ownership of a changed position.
- Even an owned open order refuses restart; the runner does not automatically
  cancel or retry it.
- A checkpoint must publish only the verified observation or refuse when a
  later account read sees intervening external activity.

The tests use temporary directories and a stateful mock exchange. Its fill query
honors the inclusive timestamp boundary; acceptance and reply failures are
independent. These tests establish local behavior, not exchange delivery,
production availability or mainnet authorization.

## Fix acceptance requirements

Ownership checkpoints must be derived from verified owned fills, never an
unchecked final account read. Replay must identify fills already represented in
the baseline, including fills at an inclusive timestamp boundary. Unexplained
holdings, open orders, malformed identities and insufficient history must hold
the copy rather than reset ownership or resend an ambiguous order. Legacy
snapshots without accounted fill identities require a documented conservative
migration policy.

Implementation and final verification are coordinated by the root agent, which
owns production edits and the shared handoff. This review owns only this file
and `tests/test_order_recovery_controls.py`.
