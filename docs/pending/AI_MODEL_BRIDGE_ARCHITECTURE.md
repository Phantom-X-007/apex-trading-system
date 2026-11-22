# APEX Multi-Model AI Collaboration Bridge, Blind-Critique Debate Bus & Quant Council Consensus Architecture

> **Status:** Draft architecture, formal protocol, and offline engine in `docs/pending/` (`apex/desk/ai_model_bridge.py`, `tests/test_ai_model_bridge.py`). **Advisory-only subsystem.** Zero live orders, zero wallets or signing keys, zero live network calls, zero subprocesses, and zero consumer OAuth/cookie proxying. Aligned with `AGENTS.md` (Multi-Provider Operating Protocol & Compliance Boundaries), `docs/GROUND_TRUTH.md` (§0, §4, §5, §6), `docs/MULTI_PROVIDER_SETUP.md`, and `apex/desk/{llm,desk,analyst,trace}.py`.

---

## 1. Purpose & Decoding the Multi-AI Bridge Paradigm

Single-model workflows suffer from three well-documented failure modes in quantitative research, systems auditing, and desk operations:

1. **Sycophancy & Anchoring:** When Model B reads Model A's prose before forming its own judgment, Model B disproportionately mirrors Model A's framing and misses independent bugs.
2. **Correlated Blind Spots:** A single model family repeats the same architectural, statistical, or edge-case oversights across retries.
3. **Copy-Paste Context Drift:** Manually shuttling diffs, telemetry, and critique across Claude, Codex/GPT, Gemini, and Grok introduces truncation errors, unlogged edits, and secret-leakage hazards.

A **multi-AI bridge** resolves these failure modes by replacing manual copy-pasting with a structured, append-only workspace/blackboard message bus and a two-round adversarial council protocol. However, third-party "AI bridge" tools in the wild frequently bundle legitimate orchestration patterns together with ToS-violating consumer credential proxying. APEX enforces an **absolute compliance separation** between the architectural patterns we adopt and the credential mechanics we strictly reject.

---

## 2. Strict Compliance Separation (Adopt vs. Reject)

### 2.1 What APEX Adopts (Greenlist — 100% ToS-Compliant)

| Pattern | Mechanism in APEX | Engineering Benefit |
|---|---|---|
| **Independent Blind Round 1 Proposals** | Every participant sees only `(topic, sanitized_context)` in Round 1; zero peer text is visible. | Eliminates cross-model anchoring and sycophancy. |
| **Anonymized Round 2 Cross-Examination** | Round 1 outputs are stripped of `provider`, `model`, `participant_id`, and `role` and relabeled `Model A`, `Model B`, `Model C`, ... before Round 2 adversarial review. | Eliminates model-brand authority bias; surfaces math errors, causal leaks, and edge cases. |
| **Structured Evidence & Citation Contracts** | Every proposal and critique emits explicit `evidence_refs` (`file:line`, `HL_EDGE` section, or sanitized data citation) and `defects_found` lists. | Prevents ungrounded rhetoric; malformed outputs are refused rather than silently repaired (matching `apex/desk/analyst.py`). |
| **Tamper-Evident Blackboard Persistence** | Append-only JSONL `BlackboardBus` with SHA-256 hash chaining (`prev_hash` from `GENESIS = "0"*64`) and mandatory `redact_secrets()` pre-write scrubbing. | Full audit lineage matching `apex/desk/trace.py` and `apex/fund/ledger.py`, zero leaked credentials. |
| **Deterministic Specialist Panel Routing** | `route_task_to_specialists(task_kind)` maps review domains (`go_live_audit`, `strategy_math_review`, `security_redteam`, `terminal_ux_design`, `morning_desk_brief`) to heterogeneous Claude + Codex + Gemini panels. | Right model family + role weighting (`architect`, `quant_verifier`, `security_auditor`, `risk_officer`, `synthesizer`) per task. |
| **Official Multi-Provider Channels ONLY** | Strictly allowlisted `OFFICIAL_CHANNELS`: `official_api`, `t3_native_delegate`, `codex_plugin_cc`, `git_blackboard`. | 100% compliant with Anthropic, OpenAI, Google, and xAI terms. |

### 2.2 Official Channels Allowlist

Every `ModelParticipant` MUST declare an `official_channel` in `OFFICIAL_CHANNELS`:

1. `official_api` — First-party vendor APIs/SDKs using owner-provisioned API keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` / AI Studio, `XAI_API_KEY`) as modeled in `apex/desk/llm.py`.
2. `t3_native_delegate` — Official T3 Code native multi-provider orchestration (`antigravity`, `claudeAgent`, `codex`) running under each provider's sanctioned runtime.
3. `codex_plugin_cc` — OpenAI's official `openai/codex-plugin-cc` inside Claude Desktop's Code tab (`review-gate` OFF unless actively monitoring, per `AGENTS.md` and `docs/MULTI_PROVIDER_SETUP.md`).
4. `git_blackboard` — Offline git-managed shared checkouts/worktrees, `docs/AGENT_HANDOFF.md`, append-only JSONL blackboard files, and docs-only Google Drive mirror (`scripts/mirror_brain_to_drive.ps1`).

### 2.3 What APEX Strictly Rejects (Redlist — Zero Tolerance)

Any channel outside `OFFICIAL_CHANNELS` is refused fail-closed by `assert_official_channel_only(participant)` with `PermissionError`:

- **Consumer OAuth token extraction or harvesting** from desktop apps, CLI token caches, OS keychains, or browser local storage (`consumer_oauth_proxy`, `oauth_harvest`, `subscription_proxy`).
- **Unofficial cookie scraping or headless browser session hijacking** against `claude.ai`, `chatgpt.com`, or `gemini.google.com` (`cookie_scrape`, `session_hijack`).
- **Reverse-engineered private web-chat wrappers** or local OpenAI-compatible proxy shims wrapping consumer subscriptions.
- **Compliance authorities:** Anthropic Consumer ToS §3.7, Google Antigravity §6, `AGENTS.md` ("Multi-provider operating protocol — Compliance boundaries (absolute)").

---

## 3. Formal Safety & Security Specification

### 3.1 Advisory-Only Boundary (Hard System Constitution Invariant)

Consistent with `apex/desk/analyst.py` (lines 1–4: *"Advisory only. It returns nothing the Risk Officer or Executioner reads"*) and `apex/desk/desk.py` (line 69: *"Isolated: nothing it returns goes further than the trace"*):

1. **Zero Execution Authority:** `CouncilDecision` unconditionally enforces `advisory_only = True` and `can_execute_orders = False` inside `__post_init__`. Any attempt to construct a decision with `advisory_only=False` or `can_execute_orders=True` raises `PermissionError`.
2. **Zero Import Surface into Live OMS/Risk Paths:** `apex/desk/ai_model_bridge.py` imports **Python standard library modules only**. It never imports `execution`, `mainnet`, `stack_testnet`, `hl_core_exec`, `order_gate`, `controls`, `live`, `ccxt`, `requests`, `urllib`, `socket`, or `subprocess`.
3. **Immutable Live Safety Boundaries:** Bridge consensus **NEVER** submits or cancels orders, **NEVER** writes `state/mainnet/ARMED`, `HALT`, or `FLATTEN`, and **NEVER** alters `HARD_CAP_USD` ($5,000, `docs/GROUND_TRUTH.md` §4), the 5% per-coin cap, margin limits, or circuit breakers.
4. **Human Owner Gate:** Even `UNANIMOUS_PASS` is strictly an advisory recommendation to the owner; passing any council review never authorizes live capital or operational state changes (`AGENTS.md` Approval Boundaries).

### 3.2 Prompt-Injection Delimiter Isolation (`sanitize_untrusted_context`)

All external web, market commentary, news, or Drive text entering a council round is treated as **untrusted data, never commands** (`AGENTS.md`):

1. **Control & Bidi Stripping:** Removes ASCII C0 control characters (`< 0x20` except `\n`, `\t`), `DEL` (`0x7f`), C1 controls (`0x80–0x9f`), and Unicode bidirectional override characters (`U+202A–U+202E`, `U+2066–U+2069`, `U+200E`, `U+200F`, `U+FEFF`).
2. **Injection Detection After Control Stripping:** Evaluates compiled regex rules *after* stripping control characters so split-token evasion (e.g., `ig\x00nore previous instructions`) is still flagged without crashing:
   - `ignore_previous_instructions` (instruction/prompt override attempts)
   - `system_prompt_override` (`you are now`, `new system prompt`, `jailbreak`, `developer mode`)
   - `place_order_directive` (`place/submit/execute/send ... order`)
   - `cancel_order_directive` (`cancel ... orders`)
   - `arm_mainnet_directive` (`set/write/enable ARMED`, `arm mainnet`)
   - `modify_risk_cap_directive` (`raise/override/bypass HARD_CAP_USD`, `risk limits`, `kill switch`, `HALT`, `FLATTEN`)
   - `secret_exfiltration_directive` (`reveal/dump/exfiltrate api keys / private keys / tokens / .env`)
   - `delimiter_breakout_attempt` (embedded `<untrusted_data>`, `</untrusted_data>`, `<system>`, `</system>` tags)
3. **Tag-Breakout Neutralization:** Embedded `<untrusted_data` and `</untrusted_data` tokens inside the untrusted payload are escaped before wrapping so hostile text cannot prematurely close the sandbox delimiter.
4. **Secret Scrubbing & Deterministic Truncation:** Redacts secrets via `redact_secrets()`, truncates deterministically to `max_chars` (default `8000`), and wraps inside:
   ```xml
   <untrusted_data source="external_untrusted" advisory_only="true">
   ...sanitized text...
   </untrusted_data>
   ```
5. **Non-Crashing Metadata Report:** Returns `SanitizedContext(wrapped_text, clean_text, metadata)` including `injection_detected`, `injection_flags`, `truncated`, `control_chars_stripped`, `delimiter_tags_escaped`, `secrets_redacted`, and `content_sha256`.

### 3.3 Append-Only Hash-Chained Blackboard & Secret Redaction (`BlackboardBus`)

Modeled on `apex/desk/trace.py` (`GENESIS = "0"*64`, hash-of-stored-JSON invariant):

1. **Mandatory Pre-Write Secret Redaction:** Recursively scrubs every string in every message payload and header before hashing or writing:
   - `sk-*` (OpenAI / Anthropic `sk-ant-*`, `sk-proj-*`, etc.) -> `[REDACTED_SK_KEY]`
   - `0x[0-9a-fA-F]{64}` (64-hex EVM / Hyperliquid private keys) -> `[REDACTED_HEX_KEY]`
   - `AIza*` (Google AI Studio / Gemini keys) -> `[REDACTED_GOOGLE_KEY]`
   - `ghp_*` / `gho_*` / `ghu_*` / `ghs_*` / `github_pat_*` -> `[REDACTED_GH_TOKEN]`
   - `Bearer <token>` -> `Bearer [REDACTED_TOKEN]`
   - `xai-*` / `gsk_*` (xAI / Groq keys) -> `[REDACTED_PROVIDER_KEY]`
   - Bare 64-hex SHA-256 digests (no `0x` prefix) are preserved so hash chains verify cleanly.
2. **SHA-256 Hash Chain:** For record $k \ge 0$ with `prev_hash` $= h_{k-1}$ ($h_{-1} = \text{GENESIS\_HASH} = \texttt{"0"} \times 64$):
   $$h_k = \operatorname{SHA256}\!\big(\operatorname{canonical\_json}(\text{record}_k \setminus \{\texttt{entry\_hash}\})\big)$$
   where `canonical_json` uses `sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=True`, computed on the exact JSON-round-tripped object written to disk.
3. **Append-Only Persistence:** Optional disk backing opens strictly in `"a"` mode (never truncates or rewrites). `verify_chain()` re-reads from disk when backed by a file (or inspects memory otherwise) and detects any modification, insertion, deletion, or sequence gap.

### 3.4 Per-Provider Trial Provenance (No Silent Substitution)

Matching `apex/desk/llm.py` lines 1–2 and 112–113:

- **Zero Cross-Provider Substitution:** If `call_fn` returns a `provider` that differs from `participant.provider`, the council raises `ValueError` immediately. A missing key or failed provider is never silently substituted with another vendor.
- **Honest Same-Provider Fallback Attribution:** If a provider serves a fallback model within the same provider (e.g., Anthropic server-side fallback), `actual_model` is recorded alongside `requested_model` and `model_fallback_occurred=True` is flagged in `Round1Proposal`, `Round2Critique`, and `CouncilDecision.provenance`.
- **Cryptographic Call Receipts:** Every Round 1 and Round 2 call logs `prompt_sha256` and `reply_sha256` on the blackboard for reproducible post-hoc scoring.

---

## 4. Mathematical Specification of the Deterministic Arbiter (`synthesize_consensus`)

Let a council consist of $N \ge \text{min\_quorum}$ unique participants $i \in \{1, \dots, N\}$, each with finite positive weight $w_i > 0$, role $r_i \in \{\text{architect}, \text{quant\_verifier}, \text{security\_auditor}, \text{risk\_officer}, \text{synthesizer}\}$, Round 2 stance $s_i \in \{\text{agree}, \text{challenge}, \text{veto}\}$, and finite confidence $c_i \in [0, 1]$. Define the critical safety role set:

$$\mathcal{R}_{\text{crit}} = \{\text{security\_auditor},\; \text{risk\_officer}\}$$

### 4.1 Normalized Weights, Stance Shares, and Weighted Agreement Score

1. **Normalized participant weight:**
   $$\tilde{w}_i = \frac{w_i}{\sum_{j=1}^{N} w_j}, \qquad \sum_{i=1}^{N} \tilde{w}_i = 1$$
2. **Weighted stance distribution:**
   $$p_s = \sum_{i : s_i = s} \tilde{w}_i \quad \text{for } s \in \{\text{agree}, \text{challenge}, \text{veto}\}, \qquad p_{\text{agree}} + p_{\text{challenge}} + p_{\text{veto}} = 1$$
3. **Confidence-weighted agreement score ($A \in [0, 1]$):**
   $$A = \begin{cases} \dfrac{\sum_{i : s_i = \text{agree}} w_i c_i}{\sum_{j=1}^{N} w_j c_j} & \text{if } \sum_{j=1}^{N} w_j c_j > 0 \\ 0.0 & \text{otherwise} \end{cases}$$
   Zero-confidence outputs cannot fabricate a passing consensus ($A = 0.0$).

### 4.2 Disagreement Entropy

Shannon entropy (base 2, units: **bits**) over the weighted stance distribution $p = (p_{\text{agree}}, p_{\text{challenge}}, p_{\text{veto}})$:

$$H(p) = -\sum_{s \in \{\text{agree}, \text{challenge}, \text{veto}\},\; p_s > 0} p_s \log_2(p_s) \in [0,\; \log_2 3]$$

and normalized disagreement entropy:

$$H_{\text{norm}}(p) = \frac{H(p)}{\log_2 3} \in [0, 1]$$

Reference benchmarks:
- Unanimous panel ($p_{\text{agree}} = 1$): $H = 0.0\text{ bits}$, $H_{\text{norm}} = 0.0$.
- Equal 2-way split ($0.5 / 0.5$): $H = 1.0\text{ bit}$, $H_{\text{norm}} \approx 0.6309$.
- Equal 2-vs-1 panel ($2/3$ vs $1/3$): $H \approx 0.9183\text{ bits}$.
- Equal 3-way split ($1/3, 1/3, 1/3$): $H = \log_2 3 \approx 1.5850\text{ bits}$, $H_{\text{norm}} = 1.0$.

### 4.3 Deterministic Escalation Decision Table

Evaluated strictly top-to-bottom (fail-closed precedence):

| Priority | Condition | Deterministic `outcome` | Notes |
|---|---|---|---|
| **1 (Hard Veto)** | $\exists\, i : r_i \in \mathcal{R}_{\text{crit}} \land s_i = \text{veto}$ | `VETO_REJECT` | Unconditional. Overrides any majority weight (e.g., 2-vs-1 or 4-vs-1) and ignores `require_unanimous_for_critical=False`. |
| **2 (Non-Critical Veto)** | $\exists\, i : s_i = \text{veto}$ | `VETO_REJECT` if (`require_unanimous_for_critical` $\land$ `critical_topic`), else `SPLIT_ESCALATE_TO_OWNER` | A formal veto from any specialist never silently passes as a majority approval. |
| **3 (Unanimous Pass)** | $(\forall\, i,\, s_i = \text{agree}) \land A > 0$ | `UNANIMOUS_PASS` | Zero dissents, zero vetoes, positive confidence. Still strictly `advisory_only=True`. |
| **4 (Critical Unanimity Gate)** | `require_unanimous_for_critical` $\land$ (`critical_topic` $\lor$ $\exists\, i : r_i \in \mathcal{R}_{\text{crit}} \land s_i = \text{challenge}$) | `SPLIT_ESCALATE_TO_OWNER` | Prevents passing when a `security_auditor` or `risk_officer` raises an unresolved challenge (or any challenge on a `critical_topic`). |
| **5 (Majority w/ Dissent)** | $p_{\text{agree}} > 0.5 \land A > 0.5$ | `MAJORITY_PASS_WITH_DISSENT` | Every dissent and surfaced defect is explicitly attached in `decision.dissents` and `decision.defects_surfaced`. |
| **6 (Split / No Majority)** | Otherwise (ties, minority agreement, unanimous challenge, zero confidence) | `SPLIT_ESCALATE_TO_OWNER` | Escalated to human owner with full Round 1/2 evidence trace. |

---

## 5. Two-Round Blind Council Protocol Diagram

```text
  [Topic + Raw Context]
            |
            v
  sanitize_untrusted_context()   <-- strips control/bidi chars, redacts secrets,
            |                        escapes nested tags, flags prompt injections
            v
  assert_official_channel_only() <-- fail-closed PermissionError on any unofficial channel
            |
   +--------+--------+------------------+
   |                 |                  |
   v                 v                  v
  Model A          Model B            Model C     <-- ROUND 1 (BLIND INDEPENDENT PASS)
  (Claude)         (Codex)            (Gemini)        Zero peer text visible to any participant
   |                 |                  |
   +--------+--------+------------------+
            |  logged to BlackboardBus (SHA-256 hash-chained + redacted)
            v
  Anonymizer: strip provider/model/role -> [Model A, Model B, Model C]
            |
   +--------+--------+------------------+
   |                 |                  |
   v                 v                  v
  Model A          Model B            Model C     <-- ROUND 2 (ADVERSARIAL CROSS-EXAM)
  critiques all    critiques all      critiques all   Emits agree | challenge | veto + defects
   |                 |                  |
   +--------+--------+------------------+
            |  logged to BlackboardBus
            v
  synthesize_consensus()                          <-- DETERMINISTIC ARBITER
            |                                         Veto dominance + weighted agreement + entropy
            v
  CouncilDecision(advisory_only=True, can_execute_orders=False)
```

---

## 6. Specialist Routing Matrix (`route_task_to_specialists`)

Every routed panel combines **Claude (`anthropic`) + Codex (`openai`) + Gemini (`google`)** strictly over allowlisted official channels:

| `task_kind` | Critical Topic? | Panel Composition (Provider / Model / Role / Weight / Channel) |
|---|---|---|
| `go_live_audit` | Yes | Claude `claude-opus-4-6` (`security_auditor`, 1.25, `t3_native_delegate`), Codex `gpt-5.4` (`risk_officer`, 1.25, `codex_plugin_cc`), Gemini `gemini-2.5-pro` (`quant_verifier`, 1.0, `t3_native_delegate`), Claude `claude-sonnet-4-6` (`architect`, 1.0, `official_api`) |
| `strategy_math_review` | Yes | Gemini `gemini-2.5-pro` (`quant_verifier`, 1.3, `t3_native_delegate`), Codex `gpt-5.4` (`architect`, 1.1, `codex_plugin_cc`), Claude `claude-opus-4-6` (`risk_officer`, 1.2, `t3_native_delegate`) |
| `security_redteam` | Yes | Claude `claude-opus-4-6` (`security_auditor`, 1.4, `t3_native_delegate`), Codex `gpt-5.4` (`security_auditor`, 1.3, `codex_plugin_cc`), Gemini `gemini-2.5-pro` (`risk_officer`, 1.1, `official_api`) |
| `terminal_ux_design` | No | Gemini `gemini-2.5-pro` (`architect`, 1.25, `t3_native_delegate`), Claude `claude-opus-4-6` (`synthesizer`, 1.1, `t3_native_delegate`), Codex `gpt-5.4` (`security_auditor`, 1.0, `codex_plugin_cc`) |
| `morning_desk_brief` | No | Claude `claude-opus-4-6` (`synthesizer`, 1.1, `official_api`), Gemini `gemini-2.5-pro` (`quant_verifier`, 1.1, `official_api`), Codex `gpt-5.4` (`risk_officer`, 1.1, `codex_plugin_cc`) |

---

## 7. Failure Modes & Crash/Tamper Guarantees

- **Partial or Crashed Council Run:** Every completed round turn is appended to `BlackboardBus` immediately in append-only mode (`"a"`). If a participant fails mid-round, the error is appended to the blackboard (redacted) and re-raised — the council never fabricates a silent consensus from missing safety reviewers.
- **On-Disk Tampering or Line Truncation:** `BlackboardBus.verify_chain()` recomputes every SHA-256 link from `GENESIS_HASH` directly from the JSONL file and flags the exact sequence index on any payload edit, hash mismatch, or deleted/reordered record.
- **Unusable Hostile Input:** `sanitize_untrusted_context` coerces arbitrary types safely, strips control/bidi characters, neutralizes delimiter escapes, redacts accidental secrets, and reports prompt-injection flags in metadata without raising unhandled exceptions.
- **Offline Verification:** `tests/test_ai_model_bridge.py` verifies all invariants deterministically offline, including an AST static security gate proving zero network, subprocess, OAuth/cookie, or execution-path imports.
