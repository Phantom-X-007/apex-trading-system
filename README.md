# APEX — Institutional Market-Making, Multi-Venue Hedge Fund & Trading Terminal

**APEX** is an institutional-grade quantitative trading engine, multi-venue portfolio manager, and commercial trading terminal built around three unified pillars:

1. **Intafaced Exchange House Market Maker & Liquidity Engine** — Automated market-making (`Avellaneda-Stoikov` quoting, inventory skew, informed-flow / toxicity gating, protective exchange stops, and deterministic OMS) designed to provide deep liquidity and manage house inventory for the **Intafaced Exchange** through a clean, decoupled venue adapter boundary.
2. **Multi-Venue Systematic Hedge Fund & Cross-Venue Arbitrage Desk** — Automated portfolio construction, funding-rate carry, cross-venue basis/funding arbitrage, builder-market twin arbitrage, statistical arbitrage, trend, and volatility strategies operating across **Hyperliquid** (Perps, Spot, HIP-3 Builder markets) and expanding across **Binance, OKX, Bybit, Deribit, IC Markets (MT5), Polymarket, and Kalshi**.
3. **APEX Terminal (Unified Control Center & Licensable SaaS / White-Label Platform)** — A single, modern, zero-external-dependency institutional workspace combining **Bloomberg Terminal**-grade multi-venue telemetry, command-palette navigation (`Ctrl+K`), risk/OMS governance, and **TradingView**-class interactive canvas charting — built for our own trading desk, LP investors, and commercial licensing to hedge funds, family offices, and individual traders.

---

## Live Status vs. Architecture Roadmap (Honest Ground Truth)

APEX enforces strict causal, statistical, and operational gates ([docs/GROUND_TRUTH.md](docs/GROUND_TRUTH.md)). Nothing is claimed live until verified forward.

| Capability | Current Status | Where in Code |
|---|---|---|
| **Hyperliquid Market Data & Full-Rate Tape** | **LIVE** (24/7 recorder: BBO, 20-level L2 book, trades, funding, ctx, builder markets) | `apex/hl_recorder.py`, `apex/fullrate.py`, `apex/venue_recorder.py` |
| **Tamper-Evident Forward Ledger** | **LIVE** (SHA-256 hash chain + DigiCert/Sectigo RFC 3161 + Bitcoin OpenTimestamps + live fill chaining) | `apex/fund/ledger.py`, `apex/fund/ledger_verify.py`, `apex/fund/live_ledger.py` |
| **Systematic Paper & Forward Twins** | **LIVE** (`stack_core`, `full_stack_b`, `pilot_twin`, `netted_pilot_twin`, `carry_sameday`, `carry_glide_late`) | `apex/fund/hl_shadow.py`, `apex/fund/paper_ideas.py`, `apex/fund/netted_pilot_twin.py` |
| **Hyperliquid Testnet Execution Copy** | **LIVE** (real IOC/ALO order routing, 5-min limit watch, exchange stops, reconciliation) | `apex/live/stack_testnet.py`, `apex/live/fast_watch.py`, `apex/live/exch_stops.py` |
| **Hyperliquid Mainnet Pilot** | **BUILT & DISARMED** (`$5,000` hard cap, `2x` gross, `5%` coin cap, `10%` DD / `3%` day stops, 24 audit switches wired) | `apex/live/mainnet.py`, `apex/live/oms_switches.py`, `apex/evidence_sizing.py` |
| **APEX Terminal (Unified PC + Mobile PWA)** | **LIVE** (unified single panel at `/`, TradingView Canvas charting, multi-pane terminal, Tailscale HTTPS, role-scoped links) | `apex/app/server.py`, `apex/app/apex2_data.py`, `apex/app/brand.py`, `apex/app/static/v2/` |
| **Multi-Venue OMS Spine & Profiles** | **BUILT (ADAPTER-READY)** (idempotent `SentJournal`, cross-venue risk book, funding annualisation, venue calendars) | `apex/desk/venue_spine.py`, `apex/venue_profiles.py`, `apex/venue_calendar.py` |
| **Intafaced Exchange MM Engine** | **CORE BUILT / ADAPTER STAGED** (quoting, inventory, toxicity & stop layers ready; connects via separate-repo venue adapter) | `apex/flow_mm.py`, `apex/micro/mm.py`, `apex/adl.py`, `docs/DIRECTION.md` |
| **Tokyo Low-Latency Server & Commercial Licensing** | **PACKAGED / STAGED** (Docker Compose stack, pinned wheels, white-label `brand.py`, LP tear sheet) | `deploy/`, `apex/app/brand.py`, `scripts/verify_image_pins.py` |

> **Architectural Boundary:** Intafaced's exchange matching engine (`svc-trade`, `exchange-contract`, `svc-quant`) lives in its own repository. APEX never imports exchange internals directly; it integrates strictly through the standardized multi-venue OMS adapter interface (`apex/desk/venue_spine.py`).

---

## Core Architecture

```
                         ┌──────────────────────────────────────────┐
                         │           APEX Terminal (Web/PWA)        │
                         │  Unified Desk · TradingView Canvas Chart │
                         │  Cross-Venue Arb · Risk · LP Tear Sheet  │
                         │     White-Label / Multi-Role Access      │
                         └────────────────────┬─────────────────────┘
                                              │ Local / Tailscale HTTPS (read-mostly + audited controls)
                         ┌────────────────────▼─────────────────────┐
                         │     Governance, Risk & Evidence Layer    │
                         │  Evidence-to-Size Governor · ADL Watch   │
                         │  24 OMS Safety Switches · Kill Switches  │
                         │  Hash-Chained & Timestamped Ledger       │
                         └──────┬─────────────────────────────┬─────┘
                                │                             │
         ┌──────────────────────▼────────┐      ┌─────────────▼─────────────────────┐
         │  Systematic Alpha & Portfolio │      │  Market-Making & Cross-Venue Arb  │
         │  Funding Carry · Unlock Net   │      │  Intafaced House MM (A-S Quoting) │
         │  Trend · StatArb · Vol/Tail   │      │  Cross-Venue Funding & Basis Arb  │
         │  Clone Guard · Stress Engine  │      │  Builder (HIP-3) Twin Arb         │
         └──────────────────────┬────────┘      └─────────────┬─────────────────────┘
                                └──────────────┬──────────────┘
                                               ▼
                         ┌──────────────────────────────────────────┐
                         │      Multi-Venue OMS Spine (Idempotent)  │
                         │  Pre-Send Journal · Lookup-Before-Resend │
                         │  Cross-Venue Net/Margin Risk · Exch Stops│
                         └──┬─────────┬──────────┬──────────┬───────┘
                            ▼         ▼          ▼          ▼
                      Hyperliquid  Intafaced   CEXs (BIN/  FX/Vol/Event
                     (Perp/Spot/   Exchange   OKX/BYB/DER) (MT5/Poly/Kal)
                        HIP-3)    (Adapter)    (Staged)      (Staged)
```

---

## Operator Quick-Start (Windows PC & Server)

Day-to-day operational runbook: **[docs/RUNBOOK.md](docs/RUNBOOK.md)**

| Launcher | Purpose |
|---|---|
| `APEX Control Center.bat` | Launches the unified **APEX Terminal** (`http://127.0.0.1:8765`), [docs/CONTROL_CENTER.md](docs/CONTROL_CENTER.md) |
| `APEX Install Tasks.bat` | Registers Windows Task Scheduler jobs (keepalive, hourly fund/paper ticks, recorder, NTP clock sync) |
| `APEX Install Packages.bat` | Installs exact verified dependencies from `requirements.lock` |
| `APEX Mainnet.bat` | Real-money mainnet loop — runs **only** when explicitly armed by the owner; never auto-started |
| `deploy\pc_handover.bat` | Cleanly hands off execution from local PC to Tokyo server so no account ever has two writers |

### Operator Preflight & Verification CLIs (Read-Only)
```bash
python scripts/owner_preflight.py          # Ledger clock, paper twins, data/hl snapshot, 24 safety switches
python -m apex.evidence_sizing             # One-screen Evidence-to-Size Governor & capital caps
python -m apex.fund.ledger board           # Verified forward ledger scoreboard
python apex/fund/ledger_verify.py state/ledger --online   # Standalone cryptographic + exchange audit
```

---

## Repository Layout

- `apex/`: Core trading, research, risk, OMS, and terminal packages:
  - `apex/app/`: Unified APEX Terminal server (`server.py`), data layer (`apex2_data.py`, `data.py`, `trading.py`), white-label config (`brand.py`), kill-path verification (`kill_status.py`), SSE stream (`stream.py`), and zero-CDN frontend (`static/v2/`).
  - `apex/live/`: Execution loops (`mainnet.py`, `stack_testnet.py`, `stack_exec.py`, `hl_core_exec.py`), protective stops (`exch_stops.py`), order gate (`order_gate.py`), reconciliation (`reconcile.py`), and 24 safety switches (`oms_switches.py`).
  - `apex/desk/`: Order execution (`execution.py`), multi-venue OMS spine (`venue_spine.py`), and risk controls (`risk.py`).
  - `apex/fund/`: Forward scoring (`hl_shadow.py`, `estate_shadow.py`, `paper_ideas.py`, `pilot_twin.py`, `netted_pilot_twin.py`) and tamper-evident ledgers (`ledger.py`, `ledger_verify.py`, `live_ledger.py`).
  - `apex/strategies/`: Causal research strategies, overlays, portfolio blender, and holdout guards.
- `scripts/`: Hourly ticks (`fund_tick.py`, `paper_tick.py`, `hl_tick.py`), keepalive, preflight (`owner_preflight.py`), and read-only snapshot packager (`package_hl_snapshot.py`).
- `deploy/`: Production Docker Compose deployment for Tokyo server ([deploy/README.md](deploy/README.md)).
- `docs/`: [GROUND_TRUTH.md](docs/GROUND_TRUTH.md), [SYSTEM.md](docs/SYSTEM.md), [HL_EDGE.md](docs/HL_EDGE.md), [DIRECTION.md](docs/DIRECTION.md), [RUNBOOK.md](docs/RUNBOOK.md), [AGENT_HANDOFF.md](docs/AGENT_HANDOFF.md).
- `state/`, `data/`, `logs/`, `reports/` (git-ignored): Live state, forward ledger, market tape, and reports.

---

## For Developers & Contributors

```bash
python -m pip install -r requirements.lock       # Exact verified dependencies (optional: pip install .[research])
python -m pytest -q -p no:cacheprovider          # Full offline test suite (4,200+ tests)
python scripts/verify_image_pins.py              # Verify production Docker dependency pins
python scripts/make_lock.py --write              # Regenerate lockfile after dependency updates
```

**Engineering Mandates ([AGENTS.md](AGENTS.md) & [docs/GROUND_TRUTH.md](docs/GROUND_TRUTH.md)):**
- Strict causal integrity (no lookahead, closed-bar semantics, arrival latency, lookahead-shuffling invariance test on every new signal).
- Pre-registration in `docs/HL_EDGE.md` + `apex/trials.py` before inspecting real data; single-use sealed holdouts (`HoldoutGuard`).
- All live-affecting execution/risk changes ship **OFF by default** behind `apex/live/oms_switches.py` with failing-before / passing-after offline tests.
- Zero secrets in git, logs, or UI caches; view-only links can inspect every analytics page and execute zero controls.
