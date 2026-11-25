"""The one list of stack runners (APEX 2.0 phase 1, audit finding 2).

It was copied in eight places, the keepalive script included, and on 2026-11-20 a runner added to seven of them did not start on the
testnet, because the eighth (scripts/keepalive.ps1, which cannot import Python) did not have it. Python code imports these names;
tests/test_runner_names.py fails if the keepalive script's list differs, so the PowerShell copy cannot drift silently again.
"""
STACK_RUNNERS = ("stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all", "stack_best", "stack_dyn",
                 "stack_combo", "stack_core", "stack_omni")
PAPER_RUNNERS = ("paper",) + STACK_RUNNERS          # the Control Center's order: hl_core's own paper book first
