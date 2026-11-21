"""Deterministic simulation of APEX's live loops against an in-memory Hyperliquid (tests/sim/test_dst.py).

Why it exists
  The live loops (the testnet copy, the mainnet pilot and the exchange stops) were tested one fault at a time with hand-written fakes.
  Faults in the real world come together: a timeout while a price cascades, a crash between an order and its record, two loops on one
  account. In the style of TigerBeetle's and FoundationDB's simulation testing, a seed fixes the market, the venue's behaviour, the
  faults and the clock, so thousands of hourly passes run in seconds and any failure replays exactly from its seed.

  clock.py    the simulated clock: time.time, time.sleep, time.monotonic and pd.Timestamp.now, swapped in with monkeypatch
  venue.py    the venue: books with price-time priority, positions, margin, funding, triggers, the unified account, its info and
              exchange endpoints, and the faults it can be told to show
  world.py    one seeded world: the venues, the network between them and the loops, the owner's actions, the invariants and the trace

Nothing here sends anything anywhere: every request a loop makes is answered from memory. Nothing in apex/live is edited; the harness
only replaces what the loops read (the clock, the network, the exchange object) for the length of a test.
"""
