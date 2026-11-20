# Wiring notes for the recon items (nothing here is wired yet; all four are read-only and alert-only)

Nobody but the main agent edits scripts/fund_tick.py or apex/research_jobs.py, so the exact changes are written here.

## 1. Fund P&L reconciliation: apex/fund/ledger_recon.py

Why not apex/fund/ledger_verify.py: that file is the stand-alone paper-ledger checker ("standard library only, nothing else from APEX") and
apex/fund/ledger.py lists it in CODE, so any edit to it changes the code hash written into every ledger line. The new module sits beside it.

fund_tick step, once a day (UTC hour 0, so it covers the day just ended), isolated like the other steps so a failure cannot end the tick:

    from apex.fund import ledger_recon
    # testnet account, its own runner journal
    rep = ledger_recon.run(os.environ["HL_TESTNET_ADDRESS"], Path("state/hl_core_exec/stack/testnet/journal.jsonl"), hours=24, testnet=True)
    line = rep["line"]          # also status_line(rep); put it in the daily report beside the ledger line

- Writes only state/fund/ledger_verify.json. Add `status_line(read_json_safe(...))` to apex/daily_report.py if the report should show it.
- Mainnet: when armed, the same call with `testnet=False`, the mainnet address from state/mainnet config and that runner's journal. Not before.
- A FLAG is for the owner to read. Do not connect it to any stop, disarm or limit.
- The journal path above is my reading of where stack_testnet writes its journal (hl_status reads `t / "journal.jsonl"`): confirm the folder on the PC.
- The journals carry "equity" but, as far as the code shows, not "closed_pnl", "fees" or "funding": those three parts will read UNKNOWN until a runner
  writes them per cycle. equity_change (plain account) or equity_level (unified) is what is checked today. The testnet account is unified since 2026-11-17,
  so expect equity_level only.
- Tolerance: ledger_recon.TOL_ABS_USD (1.0) and TOL_REL (0.002 of window-start equity); a part is FLAG only over both.

## 2. Point-in-time audit: apex/pit_audit.py

Run by hand or add a research job: apex/research_jobs.py  `"pit_audit": (["-m", "apex.pit_audit"], None)` (prints the report; writes nothing).
Current result: macro load_panel RISK (ffill limit 3, close labelled by date), wallet_book.signals RISK (hour stamp earlier than known_at), unlocks RISK
(schedule as published today, unbounded ffill), notices.events OK, funding settlement-time loaders OK, daily_funding RISK (day label), two UNKNOWN.
`check_frame(df, max_age)` is for a research run to call on a frame it builds with `known_at` and `used_at`; nothing calls it yet.

## 3. Recorder retirement list: scripts/recorder_usage.py

`python scripts/recorder_usage.py` prints a table. No wiring needed. It is a heuristic (source literals only): a recorder whose folder is passed as an
argument (apex/micro/recorder.py) is not seen, and a reader that gets its folder from a variable is missed, so "NO READER" is a question, not a verdict.
Current unread: apex/venue_recorder.py (data/venues/funding; fund_tick writes it, nothing reads it yet).

## 4. tests/test_per_market.py

Tests only. No wiring.
