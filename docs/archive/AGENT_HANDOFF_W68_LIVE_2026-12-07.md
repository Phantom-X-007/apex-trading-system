# APEX handoff archive: W68 live state (rotated 2026-12-07)

Rotated verbatim from `docs/AGENT_HANDOFF.md` when W69 replaced it.

## W68 Latency & Hardening Pass - Live State (`2026-12-07`)

- **Blocker (owner only):** since about 15:44 UTC on 2026-12-06, every `Fast Gate` fails in about 2 s with "The job was not started because recent account payments have failed or your spending limit needs to be increased". That is GitHub billing, not code. Confirm with `gh api repos/Phantom-X-007/apex-trading-system/check-runs/<job-id>/annotations`. Fix it in GitHub **Settings -> Billing & plans**, then `gh run rerun <id>` each gate below. Merge only when the run is green at the exact approved SHA.
- **Cross-vendor APPROVED, waiting only on Fast Gate (merge in this order; if a head moved, it needs a new review):**
  - `#731` `e45980b2` (keepers_evm RPC and head-trust)
  - `#768` `00101331` (secp256k1 comb/GLV signer, 7.35 -> 0.60 ms)
  - `#755` `a15e98da` (hidden_edges rollups, block-based relay expiry, same-nonce candidates, 30 s chainId TTL)
  - `#769` `d813db35` (push triggers as default, drain-before-release shutdown, pre-sign `held()` lock gate)
  - `#734` `36df1f4b` (meme flatten)
  - `#760` `2da84973` (eps-optimal sizer; then close `#759` as superseded)
  - `#761` `e9fc06a0`, `#763` `978c3792`, `#765` `1c8618a6`, `#766` `c43fbc6b`, `#767` `de9d56e2`
  - `#770` `c2aef0de` (Lane A templates)
  - `#755`, `#768` and `#769` were checked as a 3-way merge-tree: clean, and the merged `keepers_evm` suite passes 503 of 504 with 1 skipped.
- **Measured latency wins (offline benches):**
  - flash sizer 4.5 -> 0.36 ms
  - sol_jito resize 869 -> 202 ms
  - Solana tx build 22 -> 1.5 ms
  - EVM sign 7.35 -> 0.60 ms
  - push wake -> cycle p50 0.043 ms, versus 450-1,500 ms polling
  - the `held()` lock check adds p50 0.3 ms
- **Follow-ups (no PR yet):**
  - Head-trust redesign for the `#731` residuals: block-number plausibility vs elapsed time, long block gaps, cold-start no-Date fork.
  - Signer nits from `#755`:
    - clamp backward NTP steps in the chainId TTL;
    - add `signedAtMs` to pending status;
    - persist `charged` before settling a late landing.
  - Document the supervisor `gracefulStopMs` of 10 s vs the 30 s drain.
  - Make `isDirectRun` case-insensitive in univ4 and sol.
  - Meme bus default: `docs/pending/meme_bus_default.md`.
  - Realized profit from `ProfitSwept`.
  - EU template keys `SOL_JITO_MAX_BORROW_LAMPORTS` / `SOL_JITO_RESIZE_BUDGET_MS`.
  - Sui sizing in the producer.
  - EVM head reuse.
  - Local Solana DEX instructions.
  - Geyser ingest: `docs/pending/geyser_ingest.md`.
  - Sizer 1:1 alternation plus 32 linear seeds.
- **Review practice:** Opus authors and Gemini reviews; a reviewer-written patch is reviewed by the other vendor. GPT reviews of Lane B signer code get cut off by its cyber filter. Everything ships DISARMED; arming, funds and deploys still need an explicit owner yes.
- **Older W68 notes (2026-12-06):** [`docs/archive/AGENT_HANDOFF_W68_2026-12-06.md`](archive/AGENT_HANDOFF_W68_2026-12-06.md).
