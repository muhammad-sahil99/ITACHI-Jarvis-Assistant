# JARVIS privacy policy

Version 1 · Last updated 2026-12-29

This policy is short because JARVIS keeps your data on your own PC. This text is a project
statement, not legal advice; have a lawyer review it before you sell or distribute JARVIS.

## What JARVIS stores on your PC

JARVIS keeps its data in `%LOCALAPPDATA%\Jarvis`:

- `providers.json` and `vault.json`: model provider URLs and API keys. Keys are encrypted when
  switch H5 is on. Keys never leave your PC except in a request to the provider you chose.
- `connectors\` : connector settings, OAuth tokens and encrypted secrets for the accounts you connect.
- `memory\jarvis.db`: long-term memory, episodes, chat history and skill notes you or the agent saved.
- `permissions.json`, `features.json`, `voice_prefs.json`, `hardware_rules.json`,
  `checkpoints.json`, `privacy.json`: your settings, task checkpoints and this consent record.
- `logs\`: error and activity logs. Chat logs hold the text of recent messages.
- `browser\`: isolated Chromium profiles used for automation.

## What leaves your PC, and when

- Nothing is sent to the JARVIS project. There is no telemetry and no analytics.
- Text goes to a model provider only when you send a chat message, use a skill or feature that
  needs a model, or a voice request is transcribed. It goes to the provider URL you set in Models.
- Connector actions send requests to the service you connected (for example Gmail, Slack or Notion).
- Web search and fetch send the query or URL to the search engine or site you asked for.
- The hardware monitor, benchmark and settings screens run locally and send nothing.

## Your choices

- Delete one memory, skill, connector or key at any time in the app.
- Uninstall with "Also delete memory, provider keys, connector tokens, browser profiles and logs"
  (`Uninstall.exe /ALL`) to remove `%LOCALAPPDATA%\Jarvis`.
- You can withdraw consent with the `privacy.withdraw` bridge route; the app then asks for consent
  again at the next start (when switch J4 is on).

## Children, changes, contact

JARVIS is a desktop tool for adults at work. Changes to this policy get a new version number; the
app asks for consent again when the version changes. This project has no company or data
controller; the person who installed JARVIS on the PC is in control of the data.
