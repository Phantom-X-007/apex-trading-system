"""The firm-wide trial count, in one place (HL_EDGE 95, FOUNDRY audit 2026-11-18).

docs/HL_EDGE.md is the registry: every registered trial cluster raises its count there, and this constant follows the latest figure written
there (section 93: "trial count 255 to 256"). hl_edge.FIRM_TRIALS, statarb.TRIALS, twin_tape.TRIALS and perp_book.FIRM_TRIALS read it, so a
deflated Sharpe computed now is deflated by every trial run so far. Before this they were set by hand and had drifted (252, 247, 252, 33).
tests/test_evidence_laneD.py holds this equal to the registry's latest count.
"""
REGISTRY_TRIALS = 290
