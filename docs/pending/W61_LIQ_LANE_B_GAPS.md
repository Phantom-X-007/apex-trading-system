# W61 A8: Track C needs that sit in Lane B or sealed folders (read-only audit, nothing edited)

- **Date:** 2026-12-04. Companion to `docs/pending/W61_LIQ_ORACLE_RATE_GAP_AUDIT.md`.
- Everything below is a request for a dedicated `lane-b` PR (owner sign-off, green Fast Gate, at most one external
  review) or, for `mev_bot/` and `contracts/`, the owner's explicit yes plus evidence (sealed MEV kit rule).
- Folders read: `sol_jito_bot/`, `mev_bot/`, `keepers_evm/`, `evm_hidden_edges_bot/`, `oracle_rebase_bot/`,
  `apex/live/order_gate.py`. No file in them was changed.

| # | Need | Where | Why (Track C item) |
|---|---|---|---|
| B1 | A shadow log of every liquidation the scanner saw that someone else executed: slot/block, protocol, obligation, bonus, the winner's tx index, and whether our planned tx would have landed first (simulated land time vs. actual). Written as append-only JSONL under `state/` so a Lane A reader can score it. | `sol_jito_bot/lending_liq_scanner.mjs` (Kamino / MarginFi / Save; no JSONL output found), `mev_bot/keeper_engine.mjs` (writes `ws_events.jsonl`, not liquidation outcomes) | O1 verification step: "shadow-log every liquidation we would have won for a week, then micro-live". Today nothing records the outcome side, so the week cannot start. |
| B2 | Measured submit-to-land latency and competitor latency per chain, exported to the O1 scorer instead of its defaults (`our_latency_ms = 80`, `competitor_median_latency_ms = 120`). | Solana Jito path in `sol_jito_bot/`, EVM keepers in `keepers_evm/` and `mev_bot/` | O1 win probability is currently an assumption. |
| B3 | EVM O1 coverage beyond HyperEVM Morpho: Aave V3 / Spark / Euler on Ethereum and L2s with flash-loan repay, in shadow first. | `keepers_evm/` (current scope: Avantis keeper and others), `mev_bot/` (HyperEVM Morpho) | Section 11 O1 lists Aave/Morpho/Euler/Spark; only Morpho-on-HyperEVM and HyperLend (Lane A indexer) are covered. |
| B4 | Turn on O4 in the runners once a Lane A producer writes the alert file: set `APEX_MANIPULATION_ALERT_PATH` (or pass `manipulation_alert_path`) for testnet first. The gate already treats a stale or malformed alert as an error; confirm the intended fail mode (block new risk, never block reductions). | `apex/live/order_gate.py` (consumer exists; opt-in; max alert age 30 s), runner launch config | Section 15 Track C 5: "the APEX self-defence rule live immediately". It is wired but has no producer and no runner sets the path. |
| B5 | An authenticated Pyth Hermes transport once the owner holds a key (Hermes returned HTTP 401 on 2026-12-04). The key must never live in code, docs or logs; read through the existing secret store. | new transport used by `apex/liq_desk/o3_oracle_lag_recorder.py` and `apex/live_public_feeds.py` | O3 Pyth rows and the OEV quorum's Pyth source are dark until then. Carries a credential, so it is a Lane B review. |
| B6 | `oracle_rebase_bot/oracle_lag_watcher.mjs` emits dry-run pre-stage plans from the same divergence/heartbeat rule. Have it append its observations in the O3 row schema (`apex.liq_desk.o3_oracle_lag_row.v1`) so Lane A can score its on-chain reads (it reads Pyth `getPriceUnsafe()` on chain, which is the true protocol-side age that Hermes cannot give). | `oracle_rebase_bot/` | O3 per-protocol lag: the on-chain Pyth age is the number the section asks for; Lane A can only see Hermes (a lower bound). |
| B7 | IBKR read-only market-data adapter for SPX options (European, SPX/SPXW) once the account exists. | new, under the broker/adapter layer (`apex/execution/brokers.py` is Lane B) | R1 SPX box. |

**B2 status: OPEN.** W62 B16 (PR #545, `keepers_evm/o1_measured_latency.mjs`) only covers part of the EVM side: the
keeper runner writes `state/paper/keepers_evm/o1_measured_latency_<chain>.json`. Idle whole-scan wall time goes under
`detect_ms_proxy_scan`, which O1 does not read. The O1 `detect_ms` appears only after at least 8 fresh scans that
simulated a candidate (eth_call + eth_estimateGas on pegkeeper / sky / avantis, not Aave). Submit-to-land, competitor
latency and the Solana Jito path are still unmeasured. A reader must reject the file once `now - asOfMs > maxSampleAgeMs`.

Owner decisions this list needs: B1-B3 and B6 touch the sealed/live bot folders (owner yes + evidence); B4 changes
live runner configuration (owner go per runner); B5 and B7 need accounts/keys only the owner can create.
