# Multi-Provider Agent Setup Runbook (Archived — Do Not Inject Every Session)

Research cutoff: `2026-11-21` · Environment: Windows 11 · Owner holds personal ChatGPT, Claude, and Google AI subscriptions.
Per-session operating rules live in `AGENTS.md` (imported by `CLAUDE.md` via `@AGENTS.md`). This runbook holds the one-time setup steps, PC prerequisite audit, and verification checklist.

---

## 1. PC Prerequisite Audit (Checked 2026-11-21)

| Prerequisite | Status on PC | Notes |
|---|---|---|
| `git` | Ready (`2.52.0.windows.1`) | Installed |
| `Node.js` (≥ 18.18) | Ready (`v22.14.0`) | Installed |
| `Codex CLI` (`@openai/codex`) | Ready (`codex-cli 0.171.0`) | Verify signed in via `codex login` (ChatGPT sub) |
| Chrome | Ready | Needed for MemoryPlugin Chrome extension (Gemini web memory) |
| Shared repo files | Ready | `AGENTS.md`, `CLAUDE.md` (`@AGENTS.md`), `HANDOFF.md` -> `docs/AGENT_HANDOFF.md`, `skills/apex-session-handoff/SKILL.md`, `scripts/mirror_brain_to_drive.ps1` |
| Google Drive for desktop | **Not installed yet** | Install Google Drive for desktop if you want `scripts/mirror_brain_to_drive.ps1` to mirror docs into `<project>-brain` for Gemini web (`gemini.google.com`) |

---

## 2. Privacy Opt-Outs (Do First in Each App)

- **ChatGPT:** `Settings -> Data controls -> Improve the model for everyone = OFF`.
- **Claude:** `Settings -> Privacy -> disable model training`.
- **Gemini:** Check `Gemini Apps Activity`. Note: Gemini Connected Apps (Google Drive) require Keep Activity ON (= retention). Use a dedicated Google account for APEX research if you want strict isolation, or accept retention in exchange for Drive access.
- **Secrets rule:** Never put `state/`, `data/`, `.env*`, `*.key`, `run.ps1`, or `state/app/token*` into the Drive mirror or shared MemoryPlugin.

---

## 3. One-Time App Wiring (~20 min manual UI clicks)

1. **ChatGPT Desktop (Codex / Work):**
   - Open `C:\Users\User\apex-trading-system` as a **LOCAL project** (folder on disk, not a cloud project). Confirm `AGENTS.md` and `skills/` auto-discovery.
   - `Settings -> Import`: import from Claude Code/Cowork with **automatic updates ON**.
2. **Claude Desktop (Code tab / Cowork):**
   - Open `C:\Users\User\apex-trading-system` in the **Code** tab (scoped to this folder only).
   - Install OpenAI's official plugin inside the Code tab:
     `/plugin marketplace add openai/codex-plugin-cc` -> `/plugin install codex@openai-codex` -> `/reload-plugins` -> `/codex:setup`.
   - Leave `review-gate` **OFF** unless actively monitoring (prevents automatic loops / usage drain).
3. **MemoryPlugin (Shared Memory across Claude + ChatGPT + Gemini Web):**
   - Add MemoryPlugin's hosted remote HTTPS MCP server to **Claude Desktop** AND **ChatGPT Desktop** (`Settings -> MCP servers`).
   - Install the MemoryPlugin **Chrome extension** for `gemini.google.com` / `claude.ai` / `chatgpt.com` and assign one dedicated APEX memory bucket.
4. **Google Drive Docs-Only Mirror (for Gemini Web Tasks):**
   - After installing Google Drive for desktop, create an empty `apex-brain` folder in Drive.
   - Preview (safe dry-run default):
     `powershell -ExecutionPolicy Bypass -File scripts\mirror_brain_to_drive.ps1 -Dest "G:\My Drive\apex-brain"`
   - Apply mirror (docs + brain files ONLY; never `.git`, code, `state/`, `data/`, or secrets):
     `powershell -ExecutionPolicy Bypass -File scripts\mirror_brain_to_drive.ps1 -Dest "G:\My Drive\apex-brain" -Apply`

---

## 4. Compliance Boundaries (Absolute)

- Never wrap or proxy consumer Claude/Google/OpenAI OAuth logins inside third-party harnesses or MCP wrappers (Anthropic Consumer ToS §3.7, Google Antigravity §6).
- Official paths only: Claude Code -> Codex via `codex-plugin-cc`; Gemini web via `gemini.google.com` + Drive docs mirror; external Gemini calls only via an AI Studio API key (never consumer subscription).

---

## 5. Verification Checklist (Run After UI Wiring)

- [ ] Codex edits a test file on a scratch branch -> Claude Code tab sees it without copy-paste.
- [ ] A Claude skill/instruction (`skills/apex-session-handoff/SKILL.md`) appears in ChatGPT after Import auto-sync.
- [ ] `/codex:review` runs from the Claude Code tab and returns a review.
- [ ] A non-secret decision saved in MemoryPlugin from Claude is recalled in ChatGPT desktop and Gemini web.
- [ ] Gemini web Tasks reads `AGENT_HANDOFF.md` from Drive `apex-brain` and accurately summarizes current state.
- [ ] Privacy opt-outs confirmed in ChatGPT, Claude, and Gemini.
- [ ] `scripts/mirror_brain_to_drive.ps1 -Apply` mirrors ONLY `AGENTS.md`, `CLAUDE.md`, `HANDOFF.md`, and `docs/` (verified zero `.git`, `state/`, `data/`, or `*.key` files in destination).
