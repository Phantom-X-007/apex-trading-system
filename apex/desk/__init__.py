"""APEX agent desk: Strategist -> Risk Officer -> Executioner, with an advisory Analyst scored on the side.

Authority is structural, not a matter of prompt wording:
  Strategist   deterministic. Mirrors the paper book's actual positions (read only).
  Analyst      LLM (Grok by default). Sees public market numbers, writes calls to a log, and has no route to orders.
  Risk Officer deterministic. The only thing that can produce a RiskDecision.
  Executioner  deterministic. Accepts only an approved RiskDecision. Venues are paper or Hyperliquid TESTNET;
               this package contains no mainnet endpoint.
Every cycle is written to a hash-chained decision trace (idea from Throne's decision_trace.py).
"""
