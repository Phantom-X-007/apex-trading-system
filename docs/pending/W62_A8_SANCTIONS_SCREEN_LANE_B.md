# W62 A8 — sanctions screening: Lane B wiring proposal (pending, not built)

**Status:** proposal only. W62 A8 (Pure Lane A) added `apex/sanctions_screen.py` and wired it into the Lane A paper/shadow decision points that target a counterparty address. The live bots are Lane B and need their own PR (label `lane-b`) with owner sign-off.

## What exists after W62 A8 (Lane A)
- `apex.sanctions_screen.load_sdn_screen(path | APEX_OFAC_SDN_FILE)` reads the owner's **local** OFAC SDN file.
  - Formats: SDN.CSV, SDN.XML or sdn_advanced.xml as text, or a plain address list.
  - The module has no network code; the owner downloads the file from https://sanctionslist.ofac.treas.gov.
  - A configured but broken or empty file raises `SanctionsListError` (fail closed).
  - No file configured gives `NO_LIST_LOADED`. Decisions are then not refused, but they carry that status.
- Hooks (each takes an optional `sanctions=` argument):
  - `meme_desk.copy_grad_rot.plan_wallet_copy`: checks the copied wallet and the token deployer.
  - `meme_desk.sniper_engine.plan_sniper`: checks the deployer, who earns creator fees from our buy.
  - `liq_desk.o1_liquidator_shadow.score_liquidation_candidate` and `evaluate_o1_liquidator_shadow_snapshot`: check `borrower_address` and an address-shaped `borrower_tag`. A match gives `VETO_SANCTIONED_COUNTERPARTY`.

## Proposed Lane B wiring (owner decides)
| Bot / path | Counterparty address | Proposed check |
|---|---|---|
| `meme_jito_bot/snipe_and_copy.mjs` (copy + snipe) | copied wallet, deployer | Refuse the opening bundle on a hit. Exits stay unblocked (hard rule: risk reductions never blocked). |
| `mev_bot/` liquidation keepers (sealed kit) | liquidation borrower | Needs a reseal; owner consent per `feedback-mev-kit-consent`. Check before building the liquidation tx. |
| `apex/live/onchain_relay_transports.py` | foreign txs in a backrun bundle (after W62 B1 I11) | Optional: refuse a bundle that backruns a tx *from* an SDN address. |
| `apex/live/stage5_7_live_executors.py` | DeFi pool / protocol contracts | Screen the contract addresses (OFAC lists contracts too, e.g. Tornado Cash). |

## Open owner decisions
1. List refresh cadence and who downloads it. Suggested: daily, with the file's sha256 logged with every decision.
2. Live bots with **no** list loaded: refuse every opening (fail closed), or run with `NO_LIST_LOADED` flagged? Suggested: fail closed for live, flagged for shadow.
3. Whether to extend screening to non-OFAC lists (EU, UN, the OpenSanctions lists Intafaced uses). These lists must stay separate from Intafaced's customer screening: three-plane isolation.
