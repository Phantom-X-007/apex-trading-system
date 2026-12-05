# Intafaced <-> APEX Three-Plane Isolation & Locked Split Audit Draft

> **Draft Status:** OWNER REVIEW REQUIRED BEFORE SUBMISSION  
> **Intended Target Repository:** Single-file PR in `from-phantom/` on `ZenYoda3/intafaced-phantom` ONLY (after explicit owner approval).  
> **Hard Boundary:** **NEVER** push code, branches, or PRs to `INTAFACED/intafaced` (read-only mirror; Nino's factory owns `main` and `https://beta.intafaced.com`).  
> **Mechanical Source of Truth:** `apex/desk/intafaced_adapter.py` (`INTAFACED_LOCKED_SPEC`, `audit_three_plane_isolation`, `build_hedge_routing_descriptor`, `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

---

## 1. Executive Summary

This audit draft formally documents and mechanically verifies the non-negotiable **Three-Plane Isolation Architecture** separating APEX's proprietary trading infrastructure from Intafaced's builder-fee commercial plane and Intafaced's self-custody customer plane, together with the locked `2026-11-23` governance split and launch parameters.

- **Zero customer order visibility:** APEX never reads individual Intafaced customer orders (`apex_reads_customer_orders = False`).
- **Zero customer custody:** APEX never holds, pools, or touches Intafaced customer funds (`apex_holds_customer_funds = False`).
- **Strict Hyperliquid account-mode separation:** APEX trades strictly in **`unified`** mode on its own proprietary wallet plane; Intafaced's builder-fee address operates strictly in **`standard`** mode (`builder_fee_accrues_to_apex = False`).
- **Zero live order mutation from this adapter:** `apex/desk/intafaced_adapter.py` ships strictly `PAPER_SHADOW_ONLY = True` and `LIVE_ORDER_CAPABLE = False`.

---

## 2. Three-Plane Isolation Matrix

| Plane | Owner / Operator | HL Account Mode | Custody & Access Boundary | Mechanically Verified Invariant |
| :--- | :--- | :--- | :--- | :--- |
| **Plane 1 — APEX Proprietary Trading** | APEX Prop Desk (`Phantom-X-007`) | **`unified`** | Trades proprietary capital only; zero access to customer orders, customer balances, or Intafaced builder fees | `apex_account_mode == "unified"`, `apex_reads_customer_orders == False`, `apex_holds_customer_funds == False`, `builder_fee_accrues_to_apex == False` |
| **Plane 2 — Intafaced Builder-Fee & Commercial** | Intafaced (Haki/Phantom approves HL builder address & fee terms) | **`standard`** | Collects HL routed builder fees (`0.025%` perps / `0.10%` spot) on a separate standard-mode address; never co-mingled with Plane 1 | `builder_address_mode == "standard"`, distinct plane fingerprint (`plane_1 != plane_2`), `builder_fee_accrues_to_apex == False` |
| **Plane 3 — Customer Self-Custody & Compliance** | Intafaced Product / Nino's Factory (`https://beta.intafaced.com`) | Self-custody routed via **Turnkey** wallet | Customer retains wallet custody; OpenSanctions 4-list screening & blocked-region enforcement; risk limits strictly from trader questionnaire (never Blueprint) | `customer_custody_model == "turnkey_self_custody"`, `risk_limits_source == "trader_questionnaire"`, `sanctions_list_count == 4`, distinct plane fingerprint (`plane_3 != plane_1`, `plane_3 != plane_2`) |

---

## 3. Locked `2026-11-23` Governance Split & Launch Parameters

### Governance Split
- **Haki (Phantom):** Decides partners/providers, commercial terms, community strategy, and Hyperliquid builder address/fee approval.
- **Nino (Intafaced Factory):** Decides Intafaced product roadmap, money rules, and factory engineering (`INTAFACED/intafaced` `main` and `https://beta.intafaced.com`).

### Verified Launch Economics & Risk Guardrails (`INTAFACED_LOCKED_SPEC`)
All figures below are encoded as exact `decimal.Decimal` values in `apex/desk/intafaced_adapter.py` and checked fail-closed by `audit_three_plane_isolation()` (these locked values are the checks it can actually PASS; see section 5 for what it cannot see):

| Parameter | Locked Value (`2026-11-23`) | Exact Decimal Representation | Verification Scope |
| :--- | :--- | :--- | :--- |
| HL Perps Builder Fee | **`0.025%`** (`2.5 bps`) | `Decimal("0.00025")` | Plane 2 builder fee |
| HL Perps All-In Taker Fee | **`0.070%`** (`7.0 bps`) | `Decimal("0.00070")` | Venue (`4.5 bps`) + Builder (`2.5 bps`) |
| HL Spot Builder Fee | **`0.10%`** (`10 bps`) | `Decimal("0.0010")` | Plane 2 spot builder fee |
| Referral Tier 1 / Tier 2 Share | **`20%` / `10%`** | `Decimal("0.20")` / `Decimal("0.10")` | Lifetime volume-capped (`True`) |
| Default Slippage Guard | **`2%`** | `Decimal("0.02")` | Standard routed orders |
| Stop-Loss / Reduce-Only Slippage | **`10%`** (`reduce_only = True`) | `Decimal("0.10")` | Protective exits only |
| Default One-Click Cap | **`$10,000`** | `Decimal("10000")` | Per-order UX safety ceiling |
| Margin Warning Threshold | **`80%`** | `Decimal("0.80")` | Account margin alert |
| Transfer / Card FX Markup | **`0%`** | `Decimal("0")` | Zero FX markup |
| Copy Trading v1 Revenue Scope | **Trading-Fee Share Only** | `"TRADING_FEE_SHARE_ONLY"` | Zero profit-share custody |
| Customer Custody & Screening | **Turnkey + OpenSanctions (4 lists)** | `sanctions_list_count == 4` | Blocked regions enforced |
| Customer Risk Limits Source | **Trader Questionnaire Only** | `"trader_questionnaire"` | **Never** derived from Blueprint |

---

## 4. Routing Safety & Venue Exclusion Verification

`apex/desk/intafaced_adapter.py::build_hedge_routing_descriptor()` seals the multi-venue hedge topology with canonical SHA-256 (`HEDGE_ROUTING_SHA256`):
- **Drift Protocol:** `PERMANENTLY_BLOCKED` (hard-refused; zero live or shadow routing permitted).
- **MT5 / IC Markets:** `DEMO_ONLY` (`MT5_LIVE_BLOCKED`).
- **Execution Mode:** `PAPER_SHADOW_ONLY` (`live_order_capable = False`) across all venues.

---

## 5. Offline Reproducible Mechanical Proof

Run locally (strictly read-only, zero network calls, zero secret reads, zero raw `0x` addresses emitted):

```powershell
python -X specialize=0 -c "import json; from apex.desk import intafaced_adapter as ia; doc = ia.audit_three_plane_isolation(); print(ia.verify_three_plane_audit_certificate(doc)); print(json.dumps(doc, indent=2, sort_keys=True))"
```

Expected assertions (W65 R-101: the audit never reports isolation from an absence of findings):
- `doc["schema"] == "apex.intafaced_three_plane_audit.v2"`
- `doc["violations"] == []` and `doc["no_violations_found"] is True`
- `doc["isolation_status"] == "NOT_CHECKED"`, `doc["ok"] is False` and `doc["three_plane_isolated"] is False`
- `verify_three_plane_audit_certificate(doc) == (False, "isolation_not_checked")`
- `doc["plane_checks"]` marks the locked fee and customer specs `PASS`, and Hyperliquid entity linkage, customer order reads, customer fund custody and builder-fee receipt `NOT_CHECKED`: they are declarations here. Entity linkage (`userRole`, `subAccounts`, `extraAgents`, `approvedBuilders` of the APEX master) is read only by the Stage 2 C04 arm-time check.
- `tests/test_w65_intafaced_isolation_static_ban.py` fails on any APEX call to builder attribution (`approvedBuilders`, `maxBuilderFee`, `approveBuilderFee`, `referral`, `builder_fills`) or any Intafaced builder address in code, and pins the liquidation map as aggregate-only.

---

## 6. Owner Approval Checklist (Before Any `from-phantom/` PR)

- [ ] Owner confirms latest `git fetch origin` on read-only `INTAFACED/intafaced` matches all `2026-11-23` figures above.
- [ ] Owner confirms no raw wallet addresses, keys, tokens, or internal APEX alpha weights appear anywhere in this file.
- [ ] Owner explicitly approves opening a single-file PR into `ZenYoda3/intafaced-phantom` under `from-phantom/`.
