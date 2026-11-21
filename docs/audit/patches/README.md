# Audit code fixes, as patches (not applied to the live branch)

The fixes made during the 2026-11-21 audit (see AUDIT_REPORT.md section 3) are kept here so they can be reviewed before they touch
the running system. `0001-...` to `0017-...` are one patch per commit (git format-patch); `ALL_FIXES.patch` is all of them together
(code and tests only), made against `ce2f50a`.

To review and apply on a branch, never on the live checkout while it runs:

    git switch -c audit-fixes
    git apply --check docs/audit/patches/ALL_FIXES.patch
    git apply docs/audit/patches/ALL_FIXES.patch
    python -m pytest -q

None changes a signal, weight or risk limit. E07 (mainnet signer) and Y01 (watcher) are stricter only. App fixes A1-A5 and A7 change
what the Control Center shows and keeps. The audit's drafted, not-applied fixes are in `../pending_fixes/` and need the owner's go.
