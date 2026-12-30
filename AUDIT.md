# JARVIS — audit against the "upgrade my existing AI desktop assistant" prompt

Date: 2026-12-27. This audit changed no source code. It answers the audit step only
("Start now with the audit only. Change no code until I approve `AUDIT.md`.").

## 1. How this audit was done

- Read all 72 tracked files (`git ls-files`): C# Core, C# WinForms App, C# installer,
  Python sidecar package, tests, docs, packaging script.
- Re-created the toolchain in this Linux workspace: .NET SDK 10.0.405 was not on PATH,
  so it was installed into `~/.dotnet` with the official `dotnet-install.sh`.
- Ran the checks below. All passed.

| Check | Command | Result |
| --- | --- | --- |
| Python syntax | `PYTHONPATH=python python3 -m compileall -q python/jarvis_ai` | exit 0 |
| Python tests | `PYTHONPATH=python python3 -m unittest discover -s python/tests` | **44 tests, OK** (5.3 s) |
| C# tests | `dotnet test tests/Jarvis.Core.Tests/Jarvis.Core.Tests.csproj` | **17 tests, passed**, 0 failed (2 s) |
| WinForms cockpit build (cross-target, not run) | `dotnet build src/Jarvis.App/Jarvis.App.csproj -p:EnableWindowsTargeting=true` | Build succeeded, 0 warnings, 0 errors |
| Installer compile check (C# 5, net48) | `dotnet build src/Jarvis.Setup/Jarvis.Setup.csproj` | Build succeeded, 0 warnings, 0 errors |

Not available in this workspace: Windows desktop, Chromium/Playwright (`playwright` is
not installed), any model provider key, any connector account, audio devices, code-signing
certificate. See `BLOCKERS.md`.

### What the existing tests actually prove

Python (fake HTTP transport and fake automation driver; no real network, browser or Windows):

- `test_providers.py` (10): multiple keys per provider, redaction, 0600 file mode; freellmapi
  introspection with custom URL + path; https/localhost URL rule; 429 on key 1 → key 2, then
  healthy key first; all keys cooled → `no_route` until the clock advances; header
  `remaining=0` routes to the next provider with no manual limits; vision requirement skips a
  text-only model; `no_provider` message; Anthropic/Gemini/OpenAI adapters; 400 is not retried
  on another provider.
- `test_connectors.py` (17): every WhatsApp state has a failure case; state classifier for
  real-world states; blockers win over chat list; ring/accept/decline; connect → ready → send
  verified; draft-only types without sending; QR needs the user and blocks AI; take-over
  blocks AI and hand-back re-reads; rate limit blocks sends; incoming call pre-empts chat;
  unconfirmed send is not success; layout change stops instead of guessing; Slack/Notion/
  Linear/Trello create+verify against a fake service; Telegram Bot send is reported
  unverifiable; errors do not include the token; catalogue has the 12 connectors with honest
  levels; API credentials are stored protected and restored; WhatsApp registry flow.
- `test_bridge.py` (3): real sidecar subprocess: ping + parallel requests + error isolation;
  key add/remove through the bridge never returns the key; clean `no_provider` error and
  shutdown.
- `test_automation.py` (10): 0..1000 grid mapping inside one display; rejects out-of-range and
  zero size; region/fit helpers; pointer drift measured from target; movement watch detects
  take-over; curved pointer path ends on target; typing plan keeps combining marks and varies
  delays; scroll plan; only http/https URLs allowed; API connector needs credentials.
- `test_connectors.py` lines 1–260 exercise the WhatsApp connector through a fake
  `AutomationService` (classifier, state machine, `CallManager`, send → verify).

C# (xUnit; real Python sidecar for the bridge tests, scripted brain/gateway for the rest):

- `HarnessTests.cs` (9): success only after read-back; executed-but-unconfirmed falls back to
  a different method; failed methods are never repeated; denied approval executes nothing;
  gateway exception in one method escalates to the next; WhatsApp send ladder switches to
  Enter and skips it for drafts; fingerprint rules; approval broker waits for UI and refuses
  when nobody listens; leases serialize on one resource and leave others free.
- `MemoryActionTests.cs` (3): remember/recall/forget through the harness; secrets are refused
  and never stored; unknown methods rejected without execution.
- `AgentTeamTests.cs` (3): Chef answers quick requests and keeps the shared conversation;
  Chef forms a team with a leader and aggregates verified results; failed methods escalate
  once to a leader and the retry uses a new method.
- `BridgeIntegrationTests.cs` (2): real sidecar — provider config round-trip without key
  leakage, `no_provider` error, concurrent requests and clean error shapes.

**Not proven by any test:** any live model call, any real WinForms screen, any real browser
page, any real desktop input, any live connector, the installer, or voice output.

## 2. Architecture (as built)

```
C# Jarvis.App  (WinForms, net10.0-windows, Jarvis.exe)
  Program → AppRuntime.Start()
    ├─ BridgeClient   ⇄  python -m jarvis_ai.sidecar   (newline JSON on stdin/stdout)
    ├─ MemoryStore        SQLite  %LOCALAPPDATA%\Jarvis\memory\jarvis.db
    ├─ ApprovalBroker     approval cards in MainForm; refuses if no UI listens
    ├─ LeaseManager       one owner per resource name
    ├─ TaskHarness         policy → execute → independent read-back → next method on failure
    ├─ BridgeActionGateway  browser.*, desktop.*, connector.<id>.<action>, memory.*
    ├─ LlmAgentBrain      builds a text prompt, asks ai.chat, parses one JSON AgentDecision
    └─ AgentTeamSystem    Chef + Atlas, Pilot, Operator, Relay, Scribe, Verifier; teams
  Views: Chat (CockpitCore HUD + composer), Agents, Teams, Connectors, Business, Models, Usage, Activity
  Ui/Theme.cs: colours, fonts, GlowButton, NavButton, CardPanel, CockpitCore, AgentRosterList

C# Jarvis.Core (net10.0): Bridge, Providers, Actions, Memory, Agents (above)

Python jarvis_ai (stdlib + optional Playwright)
  sidecar.py   Dispatcher: ping, system.info, providers.*, ai.chat, automation.execute/verify,
               connectors.*, voice.status/speak, system.shutdown
  bridge.py    8-worker thread pool, id-only replies, event broadcasts
  config.py    DEFAULT_PROVIDERS (freellmapi, gemini, anthropic, openai, openrouter, groq,
               deepseek, mistral, xai, ollama), routing, atomic save, redaction
  providers.py KeyPool, introspect, scored candidates, chat with fallback; 3 API adapters
  quota.py     Usage/KeyHealth ledger, cooldown, observed headers, manual request/token limits
  voice.py     OpenAI neural TTS file only; CallAudioRoute is an unavailable contract
  automation/  browser.py + locator.js (Playwright, CDP isolated world), desktop_win.py
               (Win32 ctypes), geometry.py, humanize.py, safety.py, service.py
  connectors/  base.py (observe/act/verify/pause/take_over/hand_back), catalog.py, secrets.py
               (DPAPI on Windows, 0600 file elsewhere), whatsapp.py (beta, browser),
               http_api.py (Slack, Notion, Linear, Trello, Telegram Bot), browser_sites.py
               (shells: telegram_personal, instagram, gmail, drive, calendar, outlook)

C# Jarvis.Setup (C# 5, net48 check) — installer + uninstaller, payload.zip embedded
windows/package.ps1 — builds Python embeddable + Playwright + Chromium + Jarvis.exe + installer
```

State lives in `%LOCALAPPDATA%\Jarvis`: `providers.json`, `quota_state.json`,
`memory\jarvis.db`, `connector-secrets.json`, `browser-profiles\`, `logs\agents.jsonl`, `voice\`.
The bridge protocol is version 1 and both sides check it.

## 3. Status key

- **DONE** — implemented in the repo and proven by passing tests here (fake services where a
  live service is needed). Live-provider, GUI and Windows behaviour still needs the checks in
  `BLOCKERS.md`.
- **PARTIAL** — real code exists, but a clear part of the requirement is not built, or it
  could not be proven here.
- **MISSING** — no implementation found.
- **BLOCKED** — the feature cannot be built or tested here at all.

No requirement is fully BLOCKED; the Linux-only limits are listed in `BLOCKERS.md`.

## 4. Feature status (all 69 IDs)

### A. Core and control

| ID | Status | Evidence and gap |
| --- | --- | --- |
| A1 | PARTIAL | `desktop_win.py`: SendInput click/move/scroll/press/type with 0..1000 grid, cursor pin, foreground-HWND check before and during typing. `browser.py` type: locates the field by accessible name, checks it is the focused editable, types with varied rhythm, reads the value back. Gap: never run on Windows; no continuous real-time stream; desktop typing checks the window, not the field. |
| A2 | PARTIAL | No UI Automation (UIA) code anywhere. No vision: screenshots exist (`desktop.screenshot`, GDI) but no model call sends images (`ai.chat` takes text only). "No-vision" structured reading exists for the browser only (visible text, links, `diagnose` flags). |
| A3 | PARTIAL | Can focus a window by title (`desktop.focus`), click/double-click/right-click, type, press keys, screenshot, observe the foreground window. Gap: no app launch, no window list, no dialog/menu handling. The agent prompt names `desktop.list_windows` and `desktop.focus_window`, which do not exist in the sidecar (see §5.1). |
| A4 | MISSING | No shell/terminal action in the gateway or sidecar, no terminal panel, no persistent sessions or tabs. |
| A5 | MISSING | No file actions (create, copy, move, rename, delete to Recycle Bin, read/edit by line range). |
| A6 | MISSING | No local file search by name or content. |
| A7 | MISSING | No Word/Excel/PowerPoint/Outlook/Access automation. (Outlook web only exists as a browser shell.) |
| A8 | PARTIAL | Isolated persistent Playwright profile per site/session (`browser-profiles\<profile>`); connector `take_over` / `hand_back` stops AI input; pointer/foreground guards (`safety.py`). Gap: no worker Windows session or VM; desktop input acts in the session where JARVIS runs; no global instant stop. |

### B. Browser (highest priority)

| ID | Status | Evidence and gap |
| --- | --- | --- |
| B1 | PARTIAL | Per-tab `asyncio.Lock`, `tab_id` per tab, max 12 tabs, popups registered as tabs, `browser.parallel` with a concurrency cap. Gap: "one worker per tab" is not enforced (no tab lease); Chromium not installed here, so no live tab test. |
| B2 | PARTIAL | Tabs: open, navigate, close, list. Profiles: one persistent Chromium profile per connector/profile name. Gap: no tab groups, windows/history/bookmarks/zoom; `accept_downloads=False` (no downloads); no uploads. |
| B3 | PARTIAL | click (single/double/right, accessible-name target, stable-two-frames check, covered/visible check), dom_click fallback, type, select, scroll, press, read, verify, diagnose. Popups become tabs. Gap: no hover, no drag, no iframe traversal (root frame only), no shadow DOM piercing, no canvas-specific action, no file upload, no checkboxes via commit beyond click/select/type. |
| B4 | MISSING | No table/list extraction, no CSV/XLSX output, no pagination follower. Page read returns text and up to 80 links. |
| B5 | MISSING | No page watcher for price/stock/slot/message changes. |
| B6 | PARTIAL | Accessible-name DOM targeting with target stability check, `browser.click → browser.dom_click → desktop.click` ladder, approval/ask-user when blocked. Gap: no API-first check, no saved skills, no session network capture, no vision. |
| B7 | PARTIAL | Curved pointer path, hover/read/press/key timing, scroll flicks (`humanize.py`); no stealth or spoofing (explicit). Later work: per-site pacing with HTTP 429/503 backoff (`pacing.py`), CAPTCHA-stop-and-ask, and a `fast` timing preset (`FAST_TIMING`, `timing_preset`) for browser actions. `timing: "fast"` is accepted only when B7 is on and `PacingTable.allows_fast(host, now)` is true (no cooldown, no stricter `pacing.json` rule); `browser.parallel` takes one preset for the batch and rejects step overrides. Tests: `test_automation.py` (preset values, speed, rejection), `test_browser_b.py` (safe-site rule, service gate, cooldowns, B7 off). Gap: the fast preset was not timed on a live browser; Chromium is not installed here. |

### C. Agents

| ID | Status | Evidence and gap |
| --- | --- | --- |
| C1 | DONE | Chef is the only agent that receives `user.message` and the only one whose text reaches the user (`EmitUser`, `AskChefAsync` reply). `askUser` is in the decision schema. Tests: `Chef_answers_quick_requests_and_keeps_the_shared_conversation`. Real LLM reply quality is not tested (needs a key). |
| C2 | PARTIAL | Named agents and roles; per-agent inbox, private memory `agent:<name>`, resource lease via `PlannedAction.Resource`; failure counters. Gap: no per-agent permissions or limits (tokens, time, actions); "ranks" are only Chef / team leader / worker. |
| C3 | PARTIAL | Teams with a named leader (Chef cannot be leader), up to 6 working agents, task board (Pending/InProgress/Done/Blocked), parallel actor loops, delegation as async `task.assign`. Gap: tasks have no dependency edges; board order is not a schedule. Test: `Chef_forms_a_team_with_a_leader_and_aggregates_verified_results`. |
| C4 | DONE | Unbounded `Channel<AgentEnvelope>` per actor; senders post and continue; messages wait for the current turn to finish. Test: team test + help escalation test. |
| C5 | DONE | `InspectAgent`, `AskStatus` (live snapshot now + `status.query` message), Agents view; agents send `help.request` / `result` / `status.reply`. Tests: all three AgentTeamTests. |
| C6 | PARTIAL | Present: researcher (`Atlas`), browser_pilot (`Pilot`), desktop_operator (`Operator`), comms (`Relay`), memory_keeper (`Scribe`), verifier, team_leader. Gap: no files or coding specialist; the researcher has no search tool (no web search/fetch action exists). |

### D. Models and quota

| ID | Status | Evidence and gap |
| --- | --- | --- |
| D1 | DONE | `config.py` defaults: freellmapi (managed quotas, OpenAI-compatible, `/models` path), Gemini, Anthropic Claude, OpenAI, OpenRouter, Groq, DeepSeek, Mistral, xAI, Ollama (local); custom provider via `providers.configure` with a new id + type. Tests: three adapters, freellmapi introspection, key split and routing. Live providers not called here. |
| D2 | PARTIAL | Multiple keys per provider, with per-key health and cooldown, and header-observed remaining requests/tokens per key. Gap: manual limits exist only as `requests` and `tokens` per provider/model (no RPM/RPD/TPM split, not per key). Tests cover 429 fallback and header-zero routing. |
| D3 | PARTIAL | Quota-aware candidate scoring, cooldowns (rate limit/quota/auth/server/network), retry with the same messages, `providers.fallback` events, model-wide cooldown for 404. Gap: no dedicated manager; voice is one fixed OpenAI TTS voice, no live voice model and no voice failover. |
| D4 | PARTIAL | `routing.model_preferences` per purpose (+300 score), provider priority; per-call `model`/`provider_id` override. Gap: no automatic easy/hard difficulty routing; `LlmAgentBrain` uses one model for every role. |

### E. Memory and skills

| ID | Status | Evidence and gap |
| --- | --- | --- |
| E1 | PARTIAL | SQLite `short_term` + `long_term`, FTS5 where available, 128-dim hashed embedding, namespaces `shared`, `agent:<name>`, `team:<id>`, `remember/recall/forget`, secret refusal, top-6 recall into each prompt. Tests: `MemoryActionTests` (3). Gap: no separate episodic store (results are remembered as normal entries with tag `agent-result`); no user UI to view/edit/delete memory (only agent actions). |
| E2 | MISSING | No skill recording or model-free replay. |
| E3 | MISSING | No teach-by-demonstration capture. |
| E4 | MISSING | Failure handling is in-action only (fingerprint no-repeat within one action, `FailedAttempts` counter). No stored failure → fix knowledge. |
| E5 | MISSING | No plugin authoring, sandbox test or install/rollback. |
| E6 | MISSING | No plugin SDK, no MCP client/server, no local authenticated API. |

### F. Voice and interface

| ID | Status | Evidence and gap |
| --- | --- | --- |
| F1 | PARTIAL | `voice.py`: OpenAI `gpt-4o-mini-tts` neural speech (no SAPI fallback) and speech-to-text `POST /v1/audio/transcriptions` (multipart, 25 MB limit, D3 key failover, key scrubbing); `voice_prefs.json` (0600) with voice, STT model and `auto_speak` (voice-by-default, on when F1 is on); routes `voice.speak`, `voice.transcribe`, `voice.preferences`, `voice.status`. App: MIC and VOICE buttons in Chat, microphone recording and mp3 playback through Windows MCI (`winmm`), Chef replies spoken when voice is on, interruption stops playback before listening, voice errors shown as text. Later work: replies are spoken sentence by sentence. `ReplySpeech.Split` (Core) makes short sentence chunks, skips markdown marks and code fences, keeps decimals/abbreviations/quotes together and splits long sentences at boundaries. `ChunkSpeechRunner` (Core) synthesizes the next chunk while the current clip plays, reports provider/playback errors and stops on cancellation. `VoiceController.SpeakAsync` calls `voice.speak` per chunk and waits for the real end of playback: `VoiceIo.WaitForPlaybackEndAsync` polls MCI `status jv_tts mode` instead of guessing from text length. Tests: `SpeechChunkTests` (splitting, prefetch order, errors, cancellation, app wiring). Tests: `test_voice_ui_f.py` (fake HTTP) for multipart body, failover, file/key errors, preferences, F1 switch. Gap: microphone, chunked playback and real end detection need real Windows audio and were not run or heard here; audio is not streamed inside one sentence (one file per sentence); two-way call audio is still not built. |
| F2 | PARTIAL | `CockpitCore` draws a rotating 1400-point particle sphere (Fibonacci lattice, three depth buckets), signal wires with travelling pulses to the left rail and right roster, voice-level reaction and LISTENING/SPEAKING states; F2 switch hides the effects. `audio_fx.py` generates four short WAV tones (`listen`, `done`, `alert`, `error`) with the standard library into `JARVIS_HOME/sounds`; route `sound.list`; the app plays them with `PlaySound` on approval, done, listening and errors. Terminal panel was built in A4. Tests: `SoundF2Tests` (WAV validity, idempotent write, F2 switch). Gap: the HUD and sounds were not viewed or heard (no running WinForms app or audio here); no morphing animation beyond the voice-level scale. |
| F3 | PARTIAL | `holo.py` validates and stores explanation panels (title, summary, up to 12 points, kind, size caps) and keeps the last 20; routes `holo.show` / `holo.list`; `holo.show` emits a `holo.show` event and is an agent tool (risk `read`, read-back through `holo.list`). `HoloWindow` opens a dark floating card with title, summary and numbered points, drag and fade-in. Tests: `HoloF3Tests`, `VoiceUiTests` (validation, event, read-back, guide, F3 switch). Gap: the window was not viewed (WinForms); it is a flat card, not a true 3D render. |
| F4 | PARTIAL | `control.py`: 13 views, `ui.open` / `ui.views` emit `ui.open` and open the matching cockpit panel; `sandbox.status` reports Docker Desktop, WSL, isolated browser profile and worker session honestly with warnings and never launches or manages them. App: Control section with panel list, role permission table and editor, and the sandbox report. Permission changes use `RolePermissionStore` (`permissions.json`) and `PermissionGuard`: every change is a `permission.change` action with risk `confirm`, so it needs its own approval card and is refused when no UI answers; saved overrides apply live to the role check and the prompt. `ui.open` is an agent tool with read-back through `ui.views`. Tests: `ControlF4Tests`, `VoiceUiTests`. Gap: the Control view was not viewed; the AI cannot change permissions or settings (only the user can); no Docker/WSL sandbox is created. |

### G. Connections

| ID | Status | Evidence and gap |
| --- | --- | --- |
| G1 | DONE | `connectors/services.py` `RestConnector` + `ServiceSpec`: Gmail (list/read/send), Drive (list/create_folder/upload/download), Calendar (list/create/get event), Docs (create/read/append), Sheets (read/write/append/create), Outlook (mail list/read/send, events), OneDrive (list/upload/download), Dropbox (list/search/metadata/upload/download). Writes verified by read-back; OAuth token from user (no sign-in window); feature switch G1. Tests: `python/tests/test_connectors_g.py` against a stateful fake cloud. Live accounts not tested. |
| G2 | DONE | Slack and Telegram Bot (earlier `http_api.py`) plus Discord (guilds/channels/send), Teams (teams/channels/send), YouTube (search/video/playlist reads), Facebook Pages (list/create post), LinkedIn (profile/create post), X (post/get/search). Sends and posts verified by read-back; switch G2. Telegram personal and Instagram stay browser shells. Tests: `test_connectors_g.py` (fake cloud). Live accounts not tested. |
| G3 | DONE | Notion and Trello (earlier) plus Shopify, WooCommerce, Stripe, PayPal (OAuth client-credentials, sandbox option), QuickBooks (SELECT-only query, invoice create), HubSpot, Zoho, Salesforce (SELECT-only SOQL, lead create), Asana, Jira (ADF description), GitHub (repos/issues). Creates verified by read-back; switches G3. Tests: `test_connectors_g.py` (fake cloud). Live accounts not tested. |
| G4 | PARTIAL | Official WhatsApp Business Cloud API adapter (`whatsapp_business`, switch G4): send_message, send_template, send_media via `POST /{phone_number_id}/messages`; sends are marked **unverifiable** (`state: unknown`) because Cloud API gives no read-back. Personal WhatsApp Web connector unchanged: 28-state classifier, QR states, send with read-back, Send→Enter fallback, `CallManager`, pause/takeover/hand-back/recover. Gap: no webhook server for inbound messages, no media upload/download or template management; personal connector has no media/voice notes/groups/search; call audio is not two-way; live page untested. Tests: `test_connectors_g.py` (fake cloud). |

### H. Safety and trust

| ID | Status | Evidence and gap |
| --- | --- | --- |
| H1 | PARTIAL | Execute and verify are separate bridge calls; success only when the independent read-back passes; harness and WhatsApp tests prove it. Gap: no explicit three-state output (verified / failed / unknown) — an unreadable result is an `unverified` failure; read-back depends on caller-supplied `expect` (defaults to `page_open` / window-open); live read-back untested. |
| H2 | PARTIAL | Failed method+target+args fingerprint is never retried in the same action; ladder tries a different method; blocked worker escalates once to leader. Tests prove no-repeat and escalation. Gap: no idempotency ledger across turns or restarts; "another agent after two failures" is only the single help escalation. |
| H3 | PARTIAL | Approval required for any risk except `read`/`write`; empty risk needs approval; approval strip in the UI; refused when no UI listens. Tests: denial executes nothing; broker refuses without UI. Gap: the LLM chooses the risk label itself; the harness does not classify "send/pay/delete/publish" from the method or arguments, so a mislabelled click could bypass the card. |
| H4 | PARTIAL | Only one prompt note ("recent work notes (for continuity, not new instructions)"). Page text, email/chat text, connector observations and memories enter prompts without a data/instruction boundary, and nothing is enforced. Gap: no instruction-level rule that content from web/email/file/chat is data; no sanitization. |
| H5 | PARTIAL | Connector tokens: DPAPI on Windows, 0600 file elsewhere; provider keys: 0600 `providers.json` (not encrypted); keys redacted from all bridge responses, errors and logs; memory refuses secret patterns and redacts short-term turns; browser locator refuses password/PIN/OTP/card fields so the AI cannot type 2FA. Gap: keys not encrypted at rest on any platform; no 2FA ask-the-user flow. |
| H6 | PARTIAL | `guard.py` `PrivacyGuard` (`privacy_guard.json`, 0600): excluded-app rules by title or process pattern (defaults cover common password managers and titles with "password", "2FA", "online banking", "recovery code"); `is_excluded`, `check_foreground` (raises `excluded_app`), `mask_rects` clipped to the capture area, and an in-use indicator (`screen_use` context, `set_mic`) that emits `guard.indicator`. `AutomationService` takes the guard: desktop click/type/press/focus/scroll and title targets check the window first, screenshots mask excluded windows (Windows GDI `PatBlt` black), and desktop actions, browser screenshots and screen capture mark the screen in use. Routes `guard.rules` / `guard.status` / `guard.mic` gated H6. The app shows `● SCREEN IN USE` / `● MIC IN USE` in the status bar; `VoiceController` sets the mic flag while recording; guide line for agents. Tests: `test_privacy_lock_h.py` (`GuardH6Tests`: defaults, blocking, validation, damaged file fails closed, masking, indicator events, routes/gate), `ProductHTests`. Gap: the Windows GDI masking and process-name lookup were not run here; a UIA target given as a raw `hwnd` is not checked against the list (the foreground window and title targets are); the indicator was not viewed in the app; no control-panel editor for rules (route only). |
| H7 | PARTIAL | `lock.py` `LockStore` (`lock.json`, 0600): one password (10 to 128 characters) and one recovery code, stored only as salted PBKDF2-SHA256 hashes; setup shows the recovery code once, recovery rotates it, change/disable/enable are supported; five wrong attempts pause 60 s and ten pause 300 s; error codes are `weak_password`, `bad_password`, `locked`, `exists`, `not_configured`. Routes `lock.status` / `setup` / `unlock` / `change` / `recover` / `disable` / `enable` gated H7 (`lock.status` still reports the feature state when H7 is off). The app checks `lock.status` after consent and shows `LockDialog` (password or recovery with a new code shown once); palette commands "Set up app lock" and "Turn off app lock". Tests: `LockH7Tests` (hashing, never plaintext, pause, recovery rotation, change/disable, routes/gate), `ProductHTests`. Gap: Windows Hello and face sign-in are not built (`windows_hello` and `face` are always false); the dialogs and start flow were compiled, not viewed on Windows; a damaged `lock.json` stops startup until the user moves it aside; no re-lock on resume or idle timeout. |
| H8 | PARTIAL | Append-only JSONL at `logs/agents.jsonl` (messages, teams, tasks, help requests, user-facing text) and the in-memory Activity view (chat, bridge events, approvals, connector calls, errors). Gap: not every action attempt/result is logged; no replay; no undo. |

### I. Hardware monitor

| ID | Status | Evidence and gap |
| --- | --- | --- |
| I1 | PARTIAL | `hardware.py` `HardwareReader` (standard library only): real CPU load (`/proc/stat` tick deltas on Linux; `GetSystemTimes` via ctypes on Windows), memory (`/proc/meminfo`; `GlobalMemoryStatusEx`), disk usage (`disk_usage`; `GetLogicalDrives`), uptime, process count and motherboard/BIOS (`/sys/class/dmi/id`; BIOS registry key). Sensors from real sources only: Linux hwmon (`temp*_input`, `fan*_input`, `in*_input`), thermal zones, `nvidia-smi`, and on Windows LibreHardwareMonitor WMI plus the ACPI thermal class. Missing sources are listed in `sensors.notes` and `available` flags; nothing is invented. Route `hardware.status`; at 2.5 s refresh in the new Hardware view with resources, sensor table, motherboard, notes and a monitor button. Tests: `test_hardware_i.py` (fixtures for every parser, fake-root reader snapshot, live Linux snapshot shape, no-invented-data checks). Gap: the Windows ctypes/WMI branches and live GPU, fan, voltage and temperature readings on real hardware were not run here (this Linux workspace exposes no sensors); no history graphs or per-process list. |
| I2 | PARTIAL | `HardwareAlertEngine`: rules saved in `hardware_rules.json` (CPU, memory, disk, CPU temperature, GPU temperature, low fan RPM; warn and critical limits, cooldown, on/off) with strict validation (a bad patch changes nothing); poll keeps active alerts, reports new/cleared, escalates warning to critical at once and repeats after the cooldown. `hardware.monitor` runs a light thread that emits `hardware.alert` and `hardware.alert_cleared`; `hardware.rules` gets and sets rules; route `hardware.status`; agent tool `hardware.status` (risk `read`, read-back by a second real read) with guide line and the rule to never guess a missing sensor. The app shows each alert in Activity and Chat, plays the alert sound and calls `NotifyChef("hardware.alert", ...)`, so Chef sees it in its inbox and answers. Hardware view has ALERTS ON/OFF and START/STOP MONITOR. Tests: `AlertEngineTests`, `HardwareSidecarTests`, `HardwareTests`. Gap: Chef reacts only when a model provider is ready; no saved alert history file and no desktop toast; thresholds are changed only through `hardware.rules`, not a full rule editor table. |

### J. Product

| ID | Status | Evidence and gap |
| --- | --- | --- |
| J1 | PARTIAL | `src/Jarvis.Setup/Setup.cs` installer/uninstaller (per-user, `installed.txt`, shortcuts, Apps & features, silent flags, `/ALL`), `windows/package.ps1` (embedded Python, Playwright, Chromium, self-contained `Jarvis.exe`, now also copies `PRIVACY.md` and `TERMS.md` and warns that the build is unsigned), C# 5 compile check passes. Gap: never built or run on Windows; no auto-update or rollback code. |
| J2 | PARTIAL | `windows/sign.ps1`: real Authenticode signing with Windows SDK `signtool.exe` (`sign /fd SHA256 /tr <timestamp> /td SHA256`, then `verify /pa /v`); certificate from `JARVIS_SIGN_CERT` + `JARVIS_SIGN_PASSWORD`, `JARVIS_SIGN_THUMB` or `JARVIS_SIGN_SUBJECT` in the environment; stops with a clear message when no certificate is set. Gap: no code-signing certificate in this workspace, so the script was never run; the installer stays unsigned until the owner buys a certificate and runs the script. |
| J3 | MISSING | No SaaS backend (accounts, licences, billing, sync). Local-first only. A real one needs a cloud provider, accounts and payment service; it was not built. |
| J4 | PARTIAL | `PRIVACY.md` and `TERMS.md` (version 1, marked as not legal advice; installer copies both); `privacy.py` `ConsentStore` writes `privacy.json` (accepted flag, policy version, time, name, withdraw time; atomic write, 0600); routes `privacy.status`, `privacy.accept`, `privacy.withdraw` (accept/withdraw gated by J4; an older policy version is not current); app first-run `ConsentDialog` shows both documents in tabs, keeps ACCEPT disabled until the box is ticked, and `Program.cs` reads consent back from the sidecar before opening the main window. Tests: `test_product_j.py`, `ProductTests`. Gap: the dialog was not viewed on a desktop; withdrawal is only through the route (no Control Center control); the documents need a lawyer's review before sale. |
| J5 | PARTIAL | C# `TaskCheckpointStore` saves `checkpoints.json` (atomic write, last 50, damaged file moved aside not overwritten). In a Chef turn with actions, a checkpoint is created and a step is appended only after the action read-back passes; a failed or blocked step marks it `blocked`, a role limit marks it `paused`, a finished turn marks it `completed`. `ResumeCheckpointAsync(id?)` sends the goal, the verified steps (do not repeat) and where it stopped; without an id it takes the newest unfinished task. Chat commands `/checkpoints` and `/resume <id>`; guide line for J5; J5 switch off saves nothing and refuses resume. Tests: `ProductTests` (store, corrupt file, cap, blocked→resume→completed, resume without id, plain completion, switch off). Gap: Chat commands not viewed in the app; only Chef turns are checkpointed, not each worker task; no Control Center list panel. |
| J6 | PARTIAL | `benchmark.py`: six real local tasks (file write + read-back, file search, terminal echo with exit code/output check, skill save + read-back, holo panel + list check, hardware read) run through the real sidecar routes and `automation.verify`; a task counts only when the read-back says verified; reports per-task status and the verified completion rate against the 70% goal (audit target). Routes `benchmark.run` / `benchmark.list` gated by J6; report saved in `benchmarks.json` (last 10 runs); CLI `python -m jarvis_ai.benchmark`. Tests: `test_product_j.py` (live run, failing read-back counts as failure, I1-off skip, below 70% goal, switch gate, history cap). Gap: measures local verified tool tasks, not model-driven end-to-end goal completion; hardware task depends on the machine; no UI button (CLI/route only). |

### K. New features

| ID | Status | Evidence and gap |
| --- | --- | --- |
| K1 | PARTIAL | `src/Jarvis.Core/Features/CommandPalette.cs` `CommandCatalog` lists 12 panel commands plus stop/resume, daily briefing, end-of-day report, self-health scan and phone companion start/stop; `Filter` needs every query word to match the title, hint, keywords or id (case-insensitive). `src/Jarvis.App/Views/CommandPalette.cs` is the palette form; `MainForm` registers Ctrl+Shift+Space (Ctrl+Alt+S stays STOP) and runs the chosen command. Tests: `ProductKTests`. Gap: the form and hotkey were compiled, not viewed on Windows. |
| K2 | PARTIAL | Live agent roster on every screen; Agents and Teams views; connector pause/take-over/hand-back. Gap: browser tabs are not shown (only `browser.list_tabs` over the bridge); no pause/take-over of an agent or a browser tab. |
| K3 | PARTIAL | `plan.py` `dry_run`: each proposed action is checked against the real tool catalogue; reports sites (URL host, connector id, local), risk (given or inferred), approval steps, missing args (tab_id, url) and unknown tools; estimates model calls (planning + one per delegation + summary) and states `executed: false`. Route `plan.dry_run` gated K3. Tests: `PlanK3Tests`. Gap: route only (no plan approval card in the UI); the model-call estimate is a rule, not a measurement. |
| K4 | PARTIAL | `scheduler.py`: `schedules.json` jobs (daily local HH:MM or every N minutes, enabled, next_run, last_run, cap 100) and event triggers (hardware.alert, hardware.alert_cleared, browser.watch, browser.download, connectors.whatsapp.call, providers.fallback; cooldown). The scheduler thread starts with the sidecar when K4 is on and emits `scheduler.due`; bridge events reach `observe_event`; routes list/save_job/delete_job/save_trigger/delete_trigger/start/stop/status. The app shows due items in Activity and Chat and passes the prompt to Chef (`NotifyChef("scheduler.due", ...)`). Tests: `SchedulerK4Tests`, `ProductKTests`. Gap: jobs and triggers are edited only through routes (no editor panel); timing follows the 15 s loop; not run on Windows. |
| K5 | PARTIAL | `briefing.py` `BriefingService`: daily briefing or end-of-day report from real routes — hardware status, quota usage, connector states, schedules, business summary, meeting action items and last benchmark; a source that is off or fails is shown as off or unavailable. Route `briefing.get`; palette entries show the report in Chat. Tests: `BriefingK5Tests`, `ProductKTests`. Gap: the Chat output was not viewed; the desktop activity log is not included; no morning briefing job is created by default. |
| K6 | PARTIAL | `inbox.py` `InboxService`: lists Gmail and Outlook inbox messages through their real connector actions (Gmail message read for headers/snippet) and lists not-connected connectors in `skipped`. Replies are saved in `inbox_drafts.json`; `send_draft` needs `confirm: true` (approval card), sends through the connector, and marks `sent` only when the read-back verifies; no read-back gives `unverified`, a failure gives `failed`. Routes inbox.list / inbox.draft / inbox.drafts / inbox.send_draft gated K6. Tests: `InboxK6Tests`. Gap: no inbox UI; only Gmail and Outlook; no attachments; live accounts untested. |
| K7 | PARTIAL | `business.py`: `business.json` store for leads (stage, next follow-up), quotes, invoices and orders; totals are computed from line items; auto numbers (Q-/INV-/ORD-year-seq); fixed status lists, order status history and paid time; `follow_ups` by date and `summary`. Routes business.list / save / delete / follow_ups / summary gated K7. The app has a Business view: a summary line (open leads, follow-ups due, unpaid invoices and total, open orders, quotes), a list picker (Leads, Quotes, Invoices, Orders, Follow-ups due), a search box, a record grid (ref, name or customer, status, amount, date, contact or detail), an editor to add or change a record (lead: name, stage, next follow-up, value, contact, source, notes; quote/invoice/order: customer, status, date, notes or tracking, items as lines `description | qty | price`) and a confirmed delete. One-click steps: ADVANCE STAGE on a lead (new → contacted → qualified → won), ADVANCE ORDER (placed → paid → shipped → delivered), MAKE INVOICE on a quote (draft invoice with the same customer and items, linked by `quote_id`, due 14 days from today) and MARK PAID on an invoice. `BusinessClient` (Core) reads `business.list`, `business.follow_ups` and `business.summary`, saves through `business.save` and returns the saved record; `BusinessActions` (Core) builds the save payloads (keeping fields the screen does not show), parses the item lines and gives the status steps. The screen logic lives in `BusinessEditor` (Core): editor fields with `StartNew`/`Load`, field checks and payload building, the quick-step label and payload (`TryBuildAction`), and the search filter (`Rows`); the WinForms view binds its boxes to it. `AppRuntime.Business` feeds the view, which shows a switch-off note when K7 is off and an error line when a route or a field is bad. `business` is also a Control Center panel name (`ui.views`). Tests: `BusinessK7Tests` (6 tests: record/summary/follow-up parsing, payload and item-line rules, editor validation/search/action labels, and three end-to-end runs against the real sidecar: list/summary/follow-ups/delete; payload saves, advance, quote→invoice→paid and order advance; and the editor flow StartNew→TryBuildPayload→SaveAsync→Load with search rows, edit keeping the id, and a blank lead name never reaching the sidecar). Gap: the Business view and editor were compiled only and not viewed on Windows; no PDF/print export or email send; no payment (MARK PAID is a record change only); single currency (USD) and no tax, discount, shipping, partial payment or refund fields; no customer book (customer text is typed per record, no dedupe); no lead→quote or order→invoice step in the screen (links are kept on edit but not shown or set); order history is stored but not shown; dates are typed (no date picker); search is local over the first 100 rows of the current list (no status filter, date filter or cross-list search); hard delete only (no archive/undo); follow-ups show only due-today-or-earlier leads with no snooze, reminder or Chef note; no reports, totals per list or CSV export; no multi-user sync; real user data was not tested. |
| K8 | PARTIAL | `documents.py`: reads the PDF text layer from content streams (plain and Flate; `Tj`, `TJ`, `Td`) with the standard library only; a PDF with no text layer is reported `needs_ocr` (no OCR is built in); encrypted PDFs are refused. `extract_fields` returns built-in emails/dates/amounts/invoice numbers or up to 12 named regexes. `fill_form` fills AcroForm text fields (`/V` plus `/NeedAppearances true`), writes a fresh classic-xref PDF and reads the values back; compressed object streams and encrypted PDFs are refused. Routes documents.read / extract / fill_form gated K8. Tests: `DocumentsK8Tests`. Gap: no OCR, encrypted PDFs, compressed object streams or appearance-stream drawing; a viewer may need to regenerate field appearance; routes only (no UI). |
| K9 | PARTIAL | `meetings.py`: `meetings.json` records with attendees and notes; action items come only from explicit marker lines (`TODO:`, `ACTION:`, `AI:`, `- [ ]`) with `@owner` and `by`/`due YYYY-MM-DD`; re-saving does not duplicate items; open/done action list with overdue flag and a verified status change. Routes meetings.list / get / save / delete / actions / action_done gated K9. Tests: `MeetingsK9Tests`. Gap: no audio capture or transcription; action extraction ignores free prose; routes only (no UI). |
| K10 | PARTIAL | `phone.py` `PhoneCompanion`: serves a mobile HTML page and a token-protected API (`Authorization: Bearer <pairing code>`) on 127.0.0.1 by default; `expose_lan: true` binds 0.0.0.0 and reports the LAN URL. Notes are saved in `companion.json` (0600). Routes phone.start / stop / status / inbox / ack gated K10. The palette can start and stop it, shows the URL and pairing code, and the app polls `phone.inbox` every 5 s, puts notes in Chat and gives them to Chef (`NotifyChef("phone.note", ...)`). Tests: `PhoneK10Tests` (real HTTP on loopback: 401 without the code, the page has no code, note to bridge, ack), `ProductKTests`. Gap: plain HTTP (no TLS), no QR code, no reply from desktop to phone; not tested on a real phone or Windows. |
| K11 | PARTIAL | `health.py` `scan`: checks every known JSON data file in the home (valid or damaged, plus leftover `.corrupt-*`), feature switches, vault, migrations, connector states, saved skills (each step must name a tool in `tools.list`) and free disk; returns per-check status, counts, `healthy` and proposed manual fixes; `applied` is always empty. Route `health.scan`; the palette command shows the result in Chat. Tests: `HealthK11Tests`, `ProductKTests`. Gap: no automatic fixes and no repair UI; the result was not viewed in the app. |
| K12 | PARTIAL | `usage_report.py`: `TaskMetricStore` saves task records in `task_metrics.json` (label, agent, status, duration, model calls, tokens, cost; last 500). `usage.report` returns provider rows from the real quota ledger with success rate and average latency, totals, and task records per task, per agent and overall (success rate, average time, tokens, cost). Route `usage.record_task` records one task. The app records by itself: `BridgeAiChat` feeds the `usage` block of each `ai.chat` reply (model, input/output tokens, cost) into an async-local turn scope (`TaskUsageScope`); `AgentTeamSystem` wraps each agent turn and writes one task row per Chef user turn, per delegated task (label = task title) or per other model turn that is not a status query (`BridgeTaskUsageSink` to `usage.record_task`, skipped when K12 is off; a failed write never breaks the turn). Timestamps are Unix epoch seconds, so the store cap is 1e10. The Usage view now shows this report: a task summary line (task count, success rate, average time, total tokens, total cost) and a task grid (time, agent, task label, status, time in seconds, model calls, tokens, cost) under the provider quota grid; `UsageReportClient` (Core) calls `usage.report` and `AppRuntime.UsageReport` feeds the view, which shows a switch-off note when K12 is off and a clear error line if the route fails. Tests: `UsageK12Tests` and `UsageTaskTests` (Chef turn, worker turn, failed turn and broken sink, K12 off, parse/scope, report client parsing and summary, and an end-to-end run against the real sidecar with a fake local OpenAI-compatible model whose row is read back from `usage.report` and through `UsageReportClient`). Gap: the Usage view was compiled only and not viewed on Windows; status-only turn batches are not recorded; the Windows app was not run. || K13 | PARTIAL | Background desktop control, technique from OpenSkydive-Windows (MIT): `automation/background.py` `BackgroundInput` posts window messages to the target window (WM_LBUTTONDOWN/UP, WM_RBUTTONDOWN/UP, WM_LBUTTONDBLCLK, WM_CHAR per UTF-16 unit, WM_KEYDOWN/UP, WM_MOUSEWHEEL with screen coordinates) after resolving the deepest child window at the point with ChildWindowFromPointEx; the physical mouse and focus do not move. A focus guard gives the foreground back if the target activated itself and the user gave no input since (last-input tick unchanged). Password fields are refused by style `ES_PASSWORD` and `EM_GETPASSWORDCHAR`, and on any failed check. Routes `desktop.bg_click`, `desktop.bg_type`, `desktop.bg_key` (one key only), `desktop.bg_scroll` (max 30 notches), gated K13. `bg_type` with a `name` fills through UIA `Value` pattern and reads the value back (`UiaClient.set_value`, verified); posted input returns `verified: false` with a note to confirm. `desktop.uia_invoke` falls back to a background click before a physical click when K13 is on. Chef's guide lists the tools only when K13 is on. Tests: `test_openskydive_l.py` (helpers, posted messages, focus guard, password refusal, UIA set-value parsing, service dispatch with a fake driver, K13 gating, uia_invoke fallback), `ProductKTests` (K13 guide line). Gap: the Win32 ctypes driver was not run on Windows; posted input is not read back; no drag, no modifier shortcuts, no OCR. |
| K14 | PARTIAL | Local speech-to-text with the built-in Windows `System.Speech` recognizer, technique from OpenSkydive-Windows (MIT): `local_speech.py` `LocalSpeech` runs a PowerShell helper (`-STA`) that loads an optional command grammar next to dictation, sets EndSilenceTimeout 430 ms (ambiguous 770 ms), recognises one request from the default microphone for 1–30 s and returns text, confidence, culture and an `accepted` flag (confidence ≥ 0.65 by default). No key, no upload, no cloud round trip. Route `voice.listen_local` gated K14; Chef's guide lists it only when K14 is on. Errors: `no_recognizer`, `speech_timeout`, `speech_unavailable`, `speech_failed`, `unsupported_platform`. The App MIC button tries local first: `VoiceController.ListenAsync` calls `voice.listen_local`; when K14 is off or the local recognizer is missing or fails (no recognizer, nothing heard, low confidence, timeout, non-Windows), `VoiceInputRouter` falls back to cloud recording and STOP calls `voice.transcribe`. While the local recognizer listens, the MIC button shows STOP and stays enabled; STOP cancels the pending `voice.listen_local` call (`CancellationToken`) and skips the cloud fallback. Tests: `test_openskydive_l.py` (argument rules, script and payload contents, confidence gate, nothing heard, error mapping, timeout/missing PowerShell, non-Windows refusal, route gating and parsing), `VoiceInputFallbackTests` (local-first order, fallback after error/exception/empty text/low confidence, K14 off, cloud record failure, no-cloud messages, STOP cancel order with no cloud fallback, app wiring), `ProductKTests` (K14 guide line). Gap: the PowerShell helper and the MIC flow were not run on Windows or with a real microphone; no streaming or barge-in. |

### Totals

| Status | Count |
| --- | --- |
| DONE | 7 (C1, C4, C5, D1, G1, G2, G3) |
| PARTIAL | 50 |
| MISSING | 12 |
| BLOCKED | 0 |

Note: this table was counted from the rows above. The rows A4–A7, B4–B5 and E2–E6 were not updated by their earlier groups even though their code and switches exist (see `README.md` and the passing tests), so those 11 MISSING rows are stale. The only real MISSING feature is J3 (needs a cloud service, accounts and payment); J2 stays off until a code-signing certificate exists. Every other switch is on (67 of 69).

## 5. Findings from reading the code (not feature rows, but they affect the plan)

1. **The tool guide given to the LLM does not match the real bridge methods.**
   `src/Jarvis.Core/Agents/LlmAgentBrain.cs` lines 124–128 tell agents to use
   `browser.snapshot`, `browser.wait_for`, `browser.find`, `desktop.list_windows`,
   `desktop.focus_window`, WhatsApp `search_chat`, `start_call`, `end_call`, and Notion
   `create_page {parent_id, title, content}`. None of those exist:
   - `automation/service.py` browser ops: open_tab, navigate, click, double_click, right_click,
     dom_click, type, select, scroll, press, read, diagnose, verify, parallel, list_tabs, close_tab.
   - `automation/service.py` desktop ops: click, double_click, right_click, move, scroll, press,
     type, focus (title_contains), screenshot, observe.
   - `connectors/whatsapp.py` actions: open_chat, read_chat, send_message, make_voice_call,
     answer_call, decline_call, hang_up.
   - `connectors/http_api.py` Notion create_page takes `database_id` + `title`.
   With a real model, every one of those calls fails with `Unknown action method` or
   `unsupported`, and the ladder has no variant for them. This is the first thing to fix:
   any real-LLM run depends on it. The test brains are scripted, so tests do not catch it.
2. **No feature switches and no migration layer.** Nothing in the code reads a feature-flag
   config. User data is handled by `normalize_config` (unknown providers kept, keys cleaned)
   and `CREATE TABLE IF NOT EXISTS`; there is no versioned migration. Rule 4 ("switches",
   "migrate user data safely") needs a small config store first.
3. **Agents talk to models as text JSON, not a tool-calling API.** One parse attempt plus one
   repair prompt; a second failure throws. No streaming. This is simple and testable, but it
   is also why the prompt's tool list is the only contract the model sees.
4. **Approval is label-based.** See H3. A method/args classifier for `send/pay/delete/publish`
   is needed to make H3 real.
5. **The sidecar loads all connectors at startup** (`ConnectorRegistry.__init__`), including
   the WhatsApp connector and six browser shells. Playwright is imported lazily and the
   Windows driver is created lazily, so startup cost is small; but "unused modules must not
   load" is not literally met for the connector objects.
6. **Voice is a dead-end route today.** `voice.speak` writes an mp3 under `JARVIS_HOME\voice`
   and nothing plays it. `call_audio_ready` is always false (test asserts it).
7. **`browser.parallel` cannot be auto-verified** (the gateway refuses to verify it). Agents
   therefore work one verified action per tab; B1 "many tabs at once" has the plumbing but no
   verified parallel story.
8. **`provider_id`/`model` override is per chat request only**; the app has no model selector
   and `LlmAgentBrain` is created once with no model.
9. **`providers.json` stores keys in plain text** (0600). Only connector tokens use DPAPI.

## 6. Proposed order of work (for your approval)

The prompt's order is: Audit → H1–H5 → B → A → E → C and D → G → F → I → J → K. After the
audit I suggest one addition before H1 and two dependency notes:

0. **Phase 0 (small, no new user features):** fix the tool-catalogue mismatch (§5.1); add a
   `features.json` switch store and a schema/migration version for user data; add "backup +
   commit before each group" as the working routine. This unblocks every later group and
   follows rule 4. (One feature group at a time; I stop and show results after each.)
1. **H1–H5:** tri-state verification result; idempotency ledger (persisted) + classifier-based
   approval; untrusted-content boundary for page/email/chat/memory text; encrypted vault for
   both provider keys and connector tokens; structured 2FA ask-user flow. These are the trust
   base for B, A and G.
2. **B (browser):** B1 tab leases and per-tab workers; B3 hover/drag/iframe/shadow DOM/upload
   plus a tool guide that matches; B4 table extraction + pagination; B5 watcher; B6 targeting
   order (API → saved skill → DOM → network → vision → input → ask); B7 site pacing and
   CAPTCHA-as-question. Needs Playwright installed here for dev tests; live sites still need
   your accounts.
3. **A (core/control):** A2 UIA tree reader + structured "no-vision" mode + vision input via
   image-capable models (the provider `needs.vision` filter already exists); A4 terminal
   sessions; A5/A6 file tools (Recycle Bin via Shell API); A7 Office adapters; A1 precision
   typing; A8 worker session/take-over/stop. A8 is the prerequisite for "work without
   disturbing the user"; on one desktop, background control is only safe for the isolated
   browser profile.
4. **E (memory/skills):** E1 memory view/edit/delete + episodic store; E2/E3 record-and-replay
   skills; E4 failure/fix knowledge; E5/E6 plugin SDK, sandbox install/rollback, MCP, local
   authenticated API.
5. **C and D:** C2 permissions/limits/ranks; C3 task dependencies; C6 files + coding
   specialists and a research search tool; D2 per-key RPM/RPD/TPM; D3 quota manager including
   voice failover; D4 small/strong model routing.
6. **G (connections):** G4 official WhatsApp Business Platform adapter first; then API
   adapters for Gmail/Drive/Calendar/Outlook/Docs/Sheets/OneDrive/Dropbox, the rest of G2 and
   G3, one-time connect each. Official APIs first.
7. **F (voice/UI):** F1 microphone + streaming STT + streaming neural TTS + playback +
   interruption + voice-by-default (and wire the existing `voice.speak`); F2 particle-sphere
   HUD, wires, terminal panel, sound; F3 holo windows; F4 AI-controlled Control Center with
   click-to-widen rules.
8. **I (hardware):** plain-code sensor reader and rule alerts to Chef.
9. **J (product):** J1 installer end-to-end + auto-update with rollback; J2 signing; J3 optional
   SaaS; J4 policy/terms/consent; J5 checkpoints/resume; J6 benchmark (≥70% verified goal).
10. **K (new features):** K1 palette/hotkey; K2 Mission Control; K3 dry run; K4 scheduler and
    triggers; K5 briefings; K6 unified inbox; K7 business pack; K8 documents; K9 meetings;
    K10 phone companion; K11 self-health; K12 usage dashboard. K3–K7 depend on G connectors;
    K2 depends on B1/A8; K11 depends on H1/H8.

I will wait for your approval of this audit before changing code. Tell me if you want the
same order or a different one, and which feature group to start with.
