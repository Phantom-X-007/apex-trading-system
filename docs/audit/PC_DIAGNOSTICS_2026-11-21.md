# PC Audit Diagnostics & Evidence Report (2026-11-21)

Read-only verification of all PC-only items from `docs/audit/AUDIT_REPORT.md` §5, `docs/audit/parts/system.md` §4, and `docs/audit/parts/strategies.md` §2 executed against real PC `data/` (13 GB), Windows Event Logs, and `state/` (`2026-11-21T13:12–13:19Z` / `21:12–21:19 WITA`). Zero secrets read or logged.

## 1. Y04 Night-Outage Root Cause (Windows Forensics)
- **System Event Log (7d):** `Id=42` (sleep) = `0`, `Id=107` (wake) = `0`, `Id=6006` (clean shutdown) = `0`, `Id=1074` (Windows Update restart) = `0`. Four BSODs (`Id=41/1001/6008`): `11-15` (`0x1e`), and three rapid crashes `11-18 07:50–08:30 WITA` (`0x1e`, `0x3b`, `0xfc`).
- **Continuous Uptime Proof (`EventLog 6013`):** 72+ hours unbroken uptime from `11-18 08:30 WITA` through `11-21 12:00 WITA`. The PC was **NOT** asleep or powered off during the `11-18` and `11-19` overnight outages.
- **Exact Root Cause (`NetworkProfile/Operational` + `latency.jsonl`):** Every overnight 11–14 h outage aligns within 4 seconds to `iPhone 2` hotspot disconnecting (~`21:00–22:00 WITA`) and Windows falling back to villa Wi-Fi (`LIVING AMPARAN` / `Amparan 2`) with broken WAN/DNS (`gaierror 11001` / `WinError 10060`) until `~08:30–09:00 WITA`. Confirms mainnet cannot run on this PC; a 24/7 Tokyo VPS is mandatory.
- **Env isolation:** `APEX_STACK_TESTNET` and `HL_TESTNET_KEY` are `False` at User, Machine, and Process scope (zero DST-4 task contamination).
- **Windows Update Active Hours:** `ActiveHoursStart=8`, `ActiveHoursEnd=2` (`02:00–08:00` unprotected).

## 2. S10 `rotation_calm` `-12.25%` Day Autopsy
- **Date & Return:** `2026-11-20` = **`-12.2502%`** (`verdict: FAILED`).
- **Exact Culprit:** Real **`-99.8615%` collapse/depeg of non-canonical wrapped spot token `XMR1` (`@260`, `XMR - Wagyu.xyz`, `isCanonical: False`)** from `507.00` (`11-19`) -> `0.702` (`11-20`, live `0.50` on `11-21`), while `XMR` perp fell `-8.24%` (`498.01 -> 456.98`). At `1 / 5 / 1.5 = 13.33%` weight, `XMR` contributed `-12.2135%`.
- **Implication:** Not a data bug; real bridged-token issuer depeg risk. Reinforces S10 canonical-spot filtering (`apex.risk_guardrails.filter_canonical_spot_pairs`).

## 3. Data Integrity, Operational State & Live Bug Caught
- **Holdout marker:** `reports/carry_timing_holdout_opened.txt` exists (`carry_timing 2026-11-21T02:39:07`).
- **Exchange stops:** `state/testnet/EXCH_STOPS` = `True`, `state/mainnet/EXCH_STOPS` = `False`.
- **Evidence backup:** `ok: true` (`2026-11-21T02:07:34Z`, `8,203` files, `0` skipped, `~/apex-evidence` at `6a2d2ea`).
- **`paper_ideas`:** `pilot_twin`, `carry_sameday`, `carry_glide_late` all enabled (`status: "waiting"`, `first_day: "2026-11-22"`).
- **2026-04-03 funding-unit seam:** **CLEAN.** Exact ratio `1.000000` (`0.999998–1.000004`) across all 10 overlap days (`2026-03-25..04-03`); coin coverage steps from `229` to `78` (`data/hl/funding_recent/`).
- **Live `predictedFundings` `BinPerp`:** Confirmed live from `api.hyperliquid.xyz/info`, and `data/venues/funding/hyperliquid/2026-11-21.jsonl.gz` is already recording `bin_rate` and `bybit_rate`.
- **ISP DNS sinkhole:** `api.bybit.com` and `www.okx.com` resolve to sinkhole IP `202.3.218.137`; `api.hyperliquid.xyz` resolves normally to CloudFront.
- **Alerts config (booleans only):** `alert_url=True`, `deadman_on=True`, `heartbeat_url=False` (external healthchecks.io dead-man URL not yet set).
- **Live production bug caught & fixed in Sprint 7:** `apex/perp_book.py:56` passed `"hl"` instead of `ratelimit.info_weight(body)` to `ratelimit.acquire(...)`, causing `macro` to fail with `TypeError` on 4 consecutive hourly ticks (`10:06Z–13:06Z`). Fixed immediately with regression test.

## 4. S14 & S18 Checks
- **S14 (`cap_study` `5e5` vs `1e6` floor, dev `2024-02-01..2025-11-10`):** Only `70` of `32,450` coin-day cells (`0.22%`) differ, all before `2024-09-15` (`0` diffs after) — low impact confirmed.
- **S18 (Forward Implementation Shortfall):** Over exact matched dates, paper order-placing runners retained **78.5%** (`paper` `+2.72%` vs `hl_core` `+3.47%`, 16d) and **64.1%** (`stack` `+3.53%` vs `full_stack` `+5.51%`, 15d) of scored returns.
