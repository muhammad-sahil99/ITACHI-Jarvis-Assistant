# Blockers — what this Linux workspace cannot build or verify

This file lists work that cannot be completed or proven here. It is updated as the upgrade
proceeds. Nothing in this file is claimed as working.

## 1. Needs Windows 10/11 x64

- **WinForms cockpit** (`src/Jarvis.App`): compiles here with 0 warnings, but is never run.
  Rendering, DPI scaling, custom title bar, approval strip, HUD animation and all seven views
  are unverified.
- **Installer and uninstaller** (`windows/package.ps1`, `src/Jarvis.Setup/Setup.cs`): the
  script throws on non-Windows (it needs `csc.exe` from .NET Framework 4.8 and the Windows
  Chromium build). `Setup.cs` compiles as C# 5 against net48 reference assemblies here; the
  executables are never produced or run, and shortcuts/registry/silent flags/`/ALL` are
  unverified.
- **Windows desktop driver** (`automation/desktop_win.py`): Win32 ctypes SendInput,
  ClipCursor, foreground window, GDI screenshot. Cannot run here.
- **Windows credential protection** (`connectors/secrets.py`): DPAPI path is Windows-only;
  only the 0600 file fallback is exercised here.
- **Windows-specific items still to build later**: Windows Hello / face sign-in (H7 gap:
  only a local password and recovery code exist; no re-lock on resume or idle timeout), code
  signing with a real certificate (J2: `windows/sign.ps1` is ready but no certificate exists
  here and the script was never run), worker Windows session or VM (A8), Recycle Bin delete
  API (A5), UI Automation (A2). The hardware monitor (I1/I2) is built with Windows ctypes,
  registry and WMI branches, but those branches and live fan/voltage/temperature/GPU readings
  cannot run here; the Linux hwmon/thermal and live resource paths are tested. The installer
  (J1) and the first-run consent dialog (J4) need a Windows desktop and were not viewed.
- **Group K UI and events**: the command palette and its Ctrl+Shift+Space hotkey (K1), the
  scheduler thread and due-task flow to Chef (K4), briefing/health output in Chat (K5, K11)
  and the phone companion (K10) were compiled and tested in Python/C# logic only. They were
  not viewed or run on Windows. Phone companion notes were tested over loopback HTTP,   not from a real phone on a LAN; the page is plain HTTP with no TLS.
- **Group H remainder (H6/H7)**: the excluded-app blocking, screenshot masking via GDI
  (`PatBlt`) and process-name lookup (`QueryFullProcessImageNameW`) are only exercised as pure
  logic here; the Windows desktop driver never ran. The `SCREEN/MIC IN USE` status label, the
  lock/unlock dialog, recovery-code display and the app-lock start gate compiled but were not
  viewed on Windows.
- **K12 automatic task recording**: verified in Core tests and end-to-end against the real sidecar
  with a local fake OpenAI-compatible model, but not run inside the Windows app. The Usage view
  shows the report (task summary line and task grid, loaded by `UsageReportClient`), but the
  WinForms view was only compiled; it was not viewed on Windows.
- **K13 background desktop input**: `automation/background.py` posts Win32 window messages and uses
  UIA `Value` fill; the message logic, focus guard and service routes are tested on Linux with a fake
  Win32 API, but the ctypes Win32 calls never ran on Windows. Posted input is not read back
  (`verified: false`); only the UIA fill is verified.
- **K14 local Windows speech**: `local_speech.py` runs a PowerShell `System.Speech` helper. The
  arguments, script contents, confidence gate and error mapping are tested on Linux with a fake
  runner; the helper was not run on Windows or with a real microphone. The App MIC button tries
  `voice.listen_local` first (STOP cancels the local call and skips the cloud fallback) and falls back to cloud recording (`voice.transcribe`) through
  `VoiceInputRouter`, which is tested with fakes only; the button flow was not run in the app.
- **K7 Business view**: the summary line, list picker, search, record grid, editor (add/change/delete),
  one-click steps (advance lead or order, make invoice from quote, mark invoice paid) and follow-ups
  list use `BusinessClient`, `BusinessActions` and `BusinessEditor`. The editor flow and quick steps
  are tested against the real sidecar in Core tests, without WinForms. The WinForms view and its new
  left-rail button were only compiled; they were not viewed on Windows.
- **Needs a cloud service**: a SaaS backend (J3) for accounts, licences, billing and sync
  was not built. JARVIS stays local-first. Auto-update with rollback (J1 gap) needs a
  release feed to download from and was not built.

## 2. Needs a real desktop session, audio and display

- Microphone/STT, speaker playback of neural TTS, call audio routing, interruption and
  voice-by-default (F1, G4) need audio devices. No audio in this workspace.
- Screen capture (`desktop.screenshot`) and mouse/keyboard control need a real Windows desktop.
- HUD and any visual review need the running WinForms app.

## 3. Needs Chromium/Playwright and live sites

- `playwright` is not installed here and Chromium is not downloaded. Playwright can be
  installed on Linux for logic/dev tests, but the following still need the user:
  - real browser automation on live sites (B1–B7),
  - WhatsApp Web sign-in by QR and live page states (G4),
  - browser connector shells (Gmail, Drive, Calendar, Outlook, Instagram, Telegram personal),
  - CAPTCHA / bot-check behaviour and site rate limits (B7).
- "No bot-detection evasion" is a design rule, not a blocker.

## 4. Needs the user's accounts, keys and tokens

- Any live model call (D1–D4, C1 real-LLM behaviour): no provider key, no freellmapi URL/key.
  All provider tests use a fake HTTP transport.
- Unified inbox and draft reply sends (K6) need connected Gmail or Outlook accounts; tests use
  a fake connector. Business data (K7), meetings (K9), schedules (K4) and task usage records
  (K12) are tested with local fixtures only. PDF reading/form filling (K8) is tested on
  simple generated PDFs; OCR for scans is not built, and encrypted or compressed-object-stream
  PDFs are refused.
- Connector API tokens and test accounts: Slack, Notion, Linear, Trello, Telegram Bot (G2, G3).
- Any other connector to be added later (G1–G3) and the official WhatsApp Business Platform
  (G4) need business accounts, OAuth apps and review by those providers.
- Code-signing certificate (J2).
- SaaS backend, billing and licence accounts (J3) if that option is chosen.
- Third-party terms of service must be followed; quota/limits in D2/D4 follow each provider's
  terms and cannot be verified without keys.

## 5. Cannot be proven by tests here even after building

- Real-LLM conversation quality and JSON reliability (only scripted brains are tested).
- Real-provider streaming, real quota headers, real 429/reset behaviour.
- Verified end-to-end completion rate for J6 (needs real tasks, sites and accounts).
- Face recognition / Windows Hello fallback (H7) on real hardware.

## 6. Useful commands that do work in this workspace

```bash
export PATH="$HOME/.dotnet:$PATH"        # .NET SDK 10.0.405 is installed in ~/.dotnet
PYTHONPATH=python python3 -m compileall -q python/jarvis_ai
PYTHONPATH=python python3 -m unittest discover -s python/tests       # 288 tests, 6 skipped
dotnet test tests/Jarvis.Core.Tests/Jarvis.Core.Tests.csproj          # 145 tests
dotnet build src/Jarvis.App/Jarvis.App.csproj -p:EnableWindowsTargeting=true
dotnet build src/Jarvis.Setup/Jarvis.Setup.csproj
```
