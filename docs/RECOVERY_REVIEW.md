# Bounded recovery review, 2026-11-12

Scope: `apex/recovery.py`, its existing tests, and new temporary-fixture
regressions in `tests/test_recovery_adversarial.py`. No live state, archives,
runners, or accounts were changed. This document records findings separately
from the root agent's implementation and recovery-drill work.

## Findings before corrections

1. Secret exclusions checked `.env` only against the leaf filename and checked
   denied directories with case-sensitive matching. Thus
   `configs/.env/credentials.json`, `configs/.AWS/credentials.json`, and
   `configs/.ENV` were included. On Windows, case variants identify the same
   kinds of sensitive paths. Check all relative path components, case-folding
   denied names and environment-file/directory prefixes. Regression fixtures
   contain explicit dummy strings only.
2. `_signature` used size, modification time, creation time (`st_ctime` on the
   tested Windows/Python 3.13 platform), and inode. A same-size rewrite followed
   by restoration of the original modification timestamp preserved all four
   fields. This was reproduced directly, then injected immediately before
   `create`'s second source collection. Metadata alone cannot establish source
   content stability on this platform. Compare a second source-content digest
   pass against the actual archived content, while retaining metadata checks.
   This detects the demonstrated change; a writer-coordinated snapshot is still
   needed for an atomic multi-file point-in-time guarantee.
3. Windows directory junctions were not rejected by `Path.is_symlink()`.
   A temporary `source/configs` junction targeting a sibling fixture directory
   outside `source` was followed and its dummy `credentials.json` was published
   inside the bundle. Reject reparse-point/junction ancestors, and ensure each
   selected path resolves inside the requested root. This is distinct from the
   source-content race: the junction remained present throughout creation.

## Verification

Initial command: `python -m pytest -q tests/test_recovery_adversarial.py`.
The sandboxed attempt could not access pytest's existing temporary/cache
directories (10 setup errors). The approved escalated rerun exercised the tests:
**10 failed in 0.27 seconds**, reproducing nine secret-exclusion failures and
one Windows consistency failure before corrections. These are acceptance tests
for exclusion and rejection behavior, not assertions that an unsafe archive
should remain accepted. Post-correction results are pending the root agent's
production changes.

Additional command: `python -m pytest -q tests/test_recovery_adversarial.py -k junction`
(approved escalation for pytest temporary fixtures): **1 failed, 10 deselected
in 0.14 seconds**, reproducing the junction escape. The fixture junction was
removed without traversing its target; the outside dummy file was preserved.

## Limits

This is a bounded offline review, not a proof against a hostile local process
that can continuously swap source paths, tamper with staging directories, or
modify an archive during verification. The checksum manifest detects accidental
corruption; it does not authenticate an archive against an attacker able to
rewrite both its contents and manifest. Existing tests cover basic traversal,
byte tampering, refusal to overwrite, publication
failure cleanup, and ordinary source modification. No operational restore or
runner startup was performed by this reviewer.
