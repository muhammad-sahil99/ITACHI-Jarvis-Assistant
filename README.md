# JARVIS — Windows desktop cockpit

A local-first JARVIS-style assistant for Windows 10/11. The hot path, UI, orchestration, policy and memory live in **C# (.NET 10 WinForms)**. Model calls, provider quotas, browser/desktop automation, connectors and voice hooks live in **Python (`jarvis_ai`)**. They talk over a small newline-delimited JSON bridge on stdin/stdout, with concurrent request handling on both sides.

> Honest status: all non-UI code is tested here on Linux; the WinForms cockpit, the installer executable and real browser/WhatsApp automation have **not** been run in this workspace (no Windows, desktop, browser or audio devices here). See [windows/INSTALL.md](windows/INSTALL.md) for exactly what was verified and what to test first on Windows.

## What is in the repo

| Path | Role |
| --- | --- |
| `src/Jarvis.Core/` | C# core: bridge client, provider client, SQLite memory (short + long term), verified action harness with method fallback and approval broker, leases, agent actor system, teams, LLM brain |
| `src/Jarvis.App/` | WinForms cockpit (`Jarvis.exe`): Chat with reactor HUD, live agent roster, Agents, Teams, Connectors, Models, Usage, Activity, approval strip, takeover controls |
| `python/jarvis_ai/` | Python sidecar: providers + quota routing, bridge, browser automation (OpenSky technique), Windows desktop driver, connectors, voice hooks |
| `python/tests/`, `tests/Jarvis.Core.Tests/` | 44 Python unit tests + 17 C# tests (including tests against the real Python sidecar) |
| `src/Jarvis.Setup/` | C# 5 installer/uninstaller source compiled by `csc.exe` into a single `JARVIS-Setup.exe` (no admin, no separate .NET/Python install) |
| `windows/package.ps1`, `windows/INSTALL.md` | One-command Windows packaging script and honest build/run instructions |
| `docs/` | Connector status table and short plan notes |

## Quick start for development (Windows)

```powershell
# prerequisites: .NET 10 SDK, 64-bit Python 3.12
py -3.12 -m pip install -r python\requirements.txt
py -3.12 -m playwright install chromium

dotnet run --project src\Jarvis.App\Jarvis.App.csproj
```

The app finds `python\jarvis_ai` in the repo and starts it as a sidecar. If your Python is not `python` on PATH, set `JARVIS_PYTHON` to the interpreter and `JARVIS_PYTHONPATH` to the folder that contains `jarvis_ai`. First run: open **Models**, add keys (or the freeLLMAPI URL + key), then **Chat**.

Build the zero-setup installer with `powershell -ExecutionPolicy Bypass -File windows\package.ps1`; see [windows/INSTALL.md](windows/INSTALL.md).

## How the important parts work

**Model routing.** `providers.json` and `quota_state.json` belong to the Python sidecar under `%LOCALAPPDATA%\Jarvis` (or `JARVIS_HOME`). freellmapi is a managed-quota OpenAI-compatible provider; direct keys are supported for OpenAI, Gemini, Claude and others. Multiple keys per provider sit in one pool. Candidates are scored by priority, quota health, latency and recency; a 429/quota/auth/network failure puts that key/model aside and falls through to the next candidate. `400`/cancelled requests do not retry. The UI only ever sees key hints. Secrets are never hardcoded.

**Chef, agents and teams.** Chef is the only agent that speaks to you. Every agent is an async actor with an inbox (non-blocking typed messages), its own short-term trace, a private memory namespace (`agent:<name>`), and access to `shared` and `team:<id>` namespaces. For bigger work Chef forms a team with a named leader (up to six workers). The leader delegates, the board tracks assigned/done/blocked tasks, and results flow back as messages. Chef can call `AskStatus` / inspect any agent's live snapshot at any time. Memory is SQLite with FTS5 where available and a deterministic local 128-dim hashed embedding; memory refuses API-key-like secrets.

**Verified actions.** The LLM only proposes `PlannedAction`s. `TaskHarness` checks policy, executes through the sidecar (or local memory), then asks for an **independent read-back** (page text/url/title checks, desktop window check, connector history/page check). Success is reported only when that read-back passes. On failure the harness tries a genuinely different method from a ladder (e.g. `browser.click` → `browser.dom_click` → `desktop.click` when a fallback point is given; WhatsApp Send button → Enter key). Failed fingerprints (method + target + args) are never repeated. Risky actions (`send`, `call`, `delete`, `spend`, `publish`) wait for an approval card; if no UI is listening they are refused. A lease serializes one resource (e.g. the personal WhatsApp account) across agents.

**Browser and desktop.** `automation/browser.py` follows the OpenSky technique: a persistent Playwright profile per site/session, multiple tabs with per-tab locks, real pointer movement along curved paths with reading pauses, natural key timing, and a CDP isolated "control world" locator that checks the right control before dispatching a click. `browser.dom_click` is the OpenSky-style commit fallback. `automation/desktop_win.py` is a Win32 ctypes driver (foreground window, SendInput, cursor confinement, GDI screenshots) for a worker desktop. Virtual-desktop isolation is implemented as an isolated browser profile plus a separate desktop/session target for desktop input — full Windows virtual desktop creation is not automated.

**Connectors.** WhatsApp is first and browser-driven (beta). Slack, Notion, Linear, Trello and Telegram Bot use the user's own tokens through the API layer (logic tested against fake services, not live accounts). Group G adds 26 API connectors behind switches G1–G4: Gmail, Drive, Calendar, Docs, Sheets, Outlook, OneDrive, Dropbox (G1); Discord, Teams, YouTube, Facebook Pages, LinkedIn, X (G2); Shopify, WooCommerce, Stripe, PayPal, QuickBooks, HubSpot, Zoho, Salesforce, Asana, Jira, GitHub (G3); WhatsApp Business Cloud API (G4). Writes are verified by read-back; sends with no read-back (WhatsApp Business, Telegram Bot) are reported as unknown. Tokens are pasted by the user (no OAuth sign-in window yet). Instagram and personal Telegram are browser-page **shells** only. Details and limits: [docs/CONNECTORS.md](docs/CONNECTORS.md).

**Voice and interface.** Group F adds voice and cockpit features behind switches F1–F4. `voice.py` calls OpenAI neural speech (`gpt-4o-mini-tts`) and speech-to-text (`POST /v1/audio/transcriptions` from a recorded WAV; no offline fallback); voice replies are on by default and a saved `voice_prefs.json` holds the voice, STT model and toggle. The Chat composer has MIC and VOICE buttons; playback, microphone recording and interruption use Windows MCI (`winmm`). The HUD draws a 1400-particle sphere, signal wires and a voice level; local WAV tones (generated by `audio_fx.py`, no download) mark listen, done, alert and error. The AI can open a holo explanation card (`holo.show`, switch F3) and a cockpit panel (`ui.open`, switch F4). The Control section holds the panel list, a role permission table whose every change needs its own approval card (`permissions.json`), and a sandbox report that only states what it finds (Docker, WSL, isolated browser profile, worker session) and never starts anything. Microphone, playback and all new windows are unverified here (no Windows or audio devices).

**Hardware monitor.** Group I adds switches I1 and I2. `hardware.py` (standard library only) reads real CPU, memory, disk, uptime and process data plus motherboard/BIOS, and sensors from hwmon, thermal zones, `nvidia-smi`, and on Windows LibreHardwareMonitor WMI and the ACPI thermal class. Missing sources are listed as notes; no reading is ever invented. Rule alerts (CPU, memory, disk, temperatures, low fan RPM) are saved in `hardware_rules.json` with warn and critical limits and a cooldown. The monitor thread emits `hardware.alert`; the app logs it, plays the alert sound, adds a Chat note and passes it to Chef (`NotifyChef`), which sees it in its inbox and answers. Chef and the verifier can call `hardware.status` (read-only, checked by a second real read). The Hardware view refreshes every 2.5 s and has ALERTS ON/OFF and START/STOP MONITOR. Windows sensor reads and live sensors on real hardware are unverified here.

**Product (group J).** `PRIVACY.md` and `TERMS.md` (version 1) explain what stays on the PC and what goes to providers. The app shows both on first start (J4) and needs a ticked box; consent is saved in `privacy.json` (`privacy.status`, `privacy.accept`, `privacy.withdraw`). Task checkpoints (J5): Chef saves a checkpoint after every verified step in `checkpoints.json`; `/checkpoints` lists them and `/resume <id>` continues from the last verified step without repeating it. Benchmark harness (J6): `python -m jarvis_ai.benchmark` (or `benchmark.run`) runs real local tool tasks with real read-back and reports the verified completion rate against the 70% goal. `windows/sign.ps1` signs the installer with your own certificate; the build is unsigned without one (J2). The installer is not built or run here; no SaaS backend (J3) or auto-update exists.

**New features (group K).** Switches K1–K12 are on. The command palette (K1, `CommandCatalog` + `CommandPalette`) opens with Ctrl+Shift+Space and can jump to any panel, STOP/RESUME, run a briefing, run a self-health scan or start/stop the phone companion. `plan.py` dry-runs a plan (K3): real tool names, sites, risks, approval steps and an estimated model-call count; it never executes. `scheduler.py` (K4) saves daily/interval jobs and event triggers in `schedules.json`, emits `scheduler.due`, and the app hands due prompts to Chef; triggers listen to real bridge events such as `hardware.alert`. `briefing.py` (K5) builds a daily briefing or end-of-day report from real routes (hardware, usage, connectors, schedules, business, meetings, benchmark) and marks a source off or unavailable instead of filling it in. `inbox.py` (K6) lists Gmail/Outlook mail through their connectors, saves replies as drafts in `inbox_drafts.json`, and sends only after `confirm: true` with a verified read-back (`unverified` when there is none). `business.py` (K7) keeps leads/follow-ups/quotes/invoices/orders in `business.json` with computed totals. `documents.py` (K8) reads PDF text layers (plain/Flate), reports `needs_ocr` for scans, extracts fields by regex and fills simple AcroForm text fields with read-back. `meetings.py` (K9) extracts action items from explicit `TODO:`/`ACTION:`/`- [ ]` lines. `phone.py` (K10) serves a pairing-code-protected phone page (loopback by default; `expose_lan: true` for LAN) whose notes reach Chef. `health.py` (K11) scans data files, connectors and skills and proposes manual fixes without changing anything. `usage_report.py` (K12) adds success rate, average latency and per-task/per-agent token and cost grouping via `usage.report` / `usage.record_task`. The app now records this by itself: each Chef chat turn and each delegated task turn writes one row (time, model calls, tokens and cost from the `ai.chat` usage block) into `task_metrics.json`, so `usage.report` shows real app usage; the K12 switch stops recording when off. The Usage view shows the report: a task summary line (count, success rate, average time, tokens, cost) and a task grid (time, agent, task, status, time in seconds, model calls, tokens, cost), loaded through `UsageReportClient`; it was compiled but not viewed on Windows. These are Python routes; most have no dedicated screen yet (the palette shows briefing/health/phone results in Chat). Phone traffic is plain HTTP, PDF form filling needs classic-xref PDFs, and none of the new UI was viewed on Windows.

**Privacy guard and app lock (group H remainder).** H6: `guard.py` holds the excluded-app list (`privacy_guard.json`, 0600; title or process patterns, with defaults for common password managers and sensitive titles). Desktop actions, focus targets and screenshots on a matching window fail with `excluded_app`; screenshots paint matching windows black via Windows GDI; screen capture and desktop actions mark the screen "in use" and microphone recording marks the mic, shown in the status bar (`● SCREEN IN USE` / `● MIC IN USE`) through the `guard.indicator` event. Routes: `guard.rules`, `guard.status`, `guard.mic`. H7: `lock.py` stores a password and a recovery code as salted PBKDF2-SHA256 hashes in `lock.json` (0600). Five wrong attempts pause for 60 s (300 s from ten). The recovery code is shown once and rotates after use. On start, `Program.cs` checks `lock.status` and opens `LockDialog`; the palette has "Set up app lock" and "Turn off app lock". Windows Hello and face sign-in are not built. The guard's Windows masking/process lookup, the lock dialogs and the start flow were compiled and tested in logic only; they were not run or viewed on Windows.

## Tests and checks run in this workspace (Linux)

```bash
PYTHONPATH=python python3 -m compileall -q python/jarvis_ai
PYTHONPATH=python python3 -m unittest discover -s python/tests      # 253 tests, pass (6 skipped)
dotnet test tests/Jarvis.Core.Tests/Jarvis.Core.Tests.csproj          # 123 tests, pass (incl. real sidecar over stdio)
dotnet build src/Jarvis.App/Jarvis.App.csproj -p:EnableWindowsTargeting=true   # cross-compiles, not run
dotnet build src/Jarvis.Setup/Jarvis.Setup.csproj                     # C# 5 compile check against net48 refs
```

The C# tests cover the harness ladder/no-repeat/policy/lease logic, memory actions and secret refusal, scripted-agent Chef/team/help-escalation flows, and bridge/provider round-trips against the real Python sidecar. They do **not** cover WinForms rendering or live third-party sites.

## Not built / limits you should know

- No Windows GUI, browser, audio, RDP or installer execution was possible here. Run `windows/INSTALL.md` on Windows before trusting the installer or the cockpit visuals.
- Personal WhatsApp has no official full-control API. The browser connector is beta, can break when WhatsApp changes its page, and can trigger account limits; no stealth or anti-bot evasion is attempted.
- Automatic two-way call audio routing is **not** built. `CallManager` classifies call states, can start/answer/end/decline via browser controls, and voice prompts use neural OpenAI TTS when available; it cannot hold a real conversation on the line.
- Browser "human-like" means curved motion, varied timing and read-before-click. It is not a guarantee of passing bot checks.
- Instagram and personal Telegram connectors are shells; only generic page open/read/click/type + manual takeover exist.
- All API connectors (Slack, Notion, Linear, Trello, Telegram Bot and the 26 group G connectors) are tested only against fake services here. No live account, token or OAuth sign-in window was used or built; the user pastes an access token or key, and short-lived tokens must be replaced by hand (PayPal refreshes itself).
- No Windows virtual-desktop API orchestration beyond the isolated browser profile and worker desktop target.
- Installer is unsigned; SmartScreen may warn. Code signing is not set up.
