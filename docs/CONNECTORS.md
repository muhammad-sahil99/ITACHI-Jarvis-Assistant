# Connector status

Labels come straight from the sidecar (`connectors.list`) and are shown in **Connectors**:

- **built** — API logic exists and is tested against a fake service here; **not** tested against a live account. Needs the user's own token.
- **beta** — browser/UI automation; needs live testing and can break when the site changes.
- **shell** — opens the site in an isolated browser profile with generic page tools only (open, read, click by name, type by name, manual takeover). Domain actions are listed as missing/planned.
- **planned** — not present.

## API connectors (group G, behind feature switches G1–G4)

All of these use the vendor's documented REST API with the user's own token or key. Writes and sends are checked by reading the object back from the service (except where the service gives no read-back, marked below). Every action name exists as `connector.<id>.<action>` for the agent tool catalogue. A 401/403 gives `needs_auth`, 429 gives `rate_limited`, a credential value never appears in an error message. Tokens are stored in the sidecar's protected store (`connector-secrets.json`) and restored on the next start; they are never shown in the UI or the list. Feature switch off → the connector refuses with `feature_disabled` and keeps its saved token.

| Group | Connector | What exists now (actions) | Verification | Missing / planned |
| --- | --- | --- | --- | --- |
| G1 | **Gmail** | `list_messages`, `read_message`, `send_message` | Send is read back with `messages.get` (subject + first recipient) | OAuth sign-in window, labels, attachments, drafts |
| G1 | **Google Drive** | `list_files`, `create_folder`, `upload_file`, `download_file` | Folder/upload read back by `files.get` (name + size); download checked against service size | OAuth window, share/permissions, move/rename, native Docs export |
| G1 | **Google Calendar** | `list_events`, `create_event`, `get_event` | Event read back by `events.get` (id + summary) | OAuth window, update/delete, recurring rules, reminders |
| G1 | **Google Docs** | `create_document`, `read_document`, `append_text` | Document read back by `documents.get` (title, text contains the appended text) | OAuth window, formatting, tables/images, comments |
| G1 | **Google Sheets** | `read_range`, `write_range`, `append_row`, `create_spreadsheet` | Range read back by `values.get` (rows present); spreadsheet by `spreadsheets.get` | OAuth window, formatting/formulas, new sheets, charts |
| G1 | **Outlook (Graph)** | `list_messages`, `read_message`, `send_message`, `list_events`, `create_event` | Send accepted (202) then checked in Sent Items (subject + recipient); event read back by `events.get` | OAuth window, attachments, move/delete, Teams meetings, shared mailboxes |
| G1 | **OneDrive (Graph)** | `list_files`, `upload_file` (≤ 4 MB), `download_file` | Upload read back by item metadata (id + size); download checked against service size | OAuth window, share links, move/delete, create folder, upload sessions > 4 MB |
| G1 | **Dropbox** | `list_folder`, `search`, `get_metadata`, `upload_file` (≤ 20 MB), `download_file` | Upload read back by `files/get_metadata` (id + size); download checked against metadata size | OAuth window, shared links, move/delete, chunked uploads |
| G2 | **Discord** | `list_guilds`, `list_channels`, `send_message` | Message read back by channel message id (content + channel) | OAuth, DMs, reactions, attachments, threads, moderation |
| G2 | **Microsoft Teams** | `list_teams`, `list_channels`, `send_message` | Channel message read back by id (content) | OAuth window, files, replies/reactions, mentions, chat messages |
| G2 | **YouTube** | `search`, `video_info`, `list_playlist_items` (read only) | n/a (reads) | OAuth window, uploads/edits, comments, playlist changes, live chat, analytics |
| G2 | **Facebook Pages** | `list_posts`, `create_post` | Post read back by `/{post-id}?fields=id,message` | OAuth window, comments, photos, scheduled posts, insights, Messenger |
| G2 | **LinkedIn** | `get_profile`, `create_post` (member UGC post) | Post read back by `GET /rest/posts/{urn}` (commentary text) | OAuth window, images/docs, comments/reactions, company pages, messaging, delete |
| G2 | **X (Twitter)** | `post_tweet`, `get_tweet`, `search_recent` | Tweet read back by `GET /2/tweets/{id}` (text) | OAuth window, media upload, threads, likes/reposts, delete, DMs |
| G3 | **Shopify** | `list_products`, `get_product`, `list_orders`, `get_order`, `create_product` | Product read back by `products/{id}.json` (id + title) | OAuth install flow, webhooks, fulfilments, inventory, refunds, customer edits |
| G3 | **WooCommerce** | `list_products`, `get_product`, `list_orders`, `create_product` | Product read back by `products/{id}` (id + name) | OAuth 1.0 sign-in, media, refunds, shipping labels, subscriptions, coupons |
| G3 | **Stripe** | `list_customers`, `list_charges`, `create_customer`, `create_payment_link` | Customer/payment link read back by id | Stripe Connect OAuth, refunds, subscriptions, payouts, webhooks |
| G3 | **PayPal** | `get_order`, `create_order`, `list_transactions` | OAuth client-credentials token; order read back by `GET /v2/checkout/orders/{id}` | OAuth window, capture/refund, subscriptions, payouts, disputes. `sandbox=1` uses the sandbox host |
| G3 | **QuickBooks** | `query` (SELECT only), `list_customers`, `create_invoice`, `get_invoice` | Invoice read back by id + total | OAuth window, token refresh, payments/refunds, invoice email, reports. Optional `base_url` for sandbox |
| G3 | **HubSpot** | `list_contacts`, `search_contacts`, `create_contact`, `create_deal` | Contact/deal read back by id + property | OAuth window, companies/tickets, pipeline moves, email sends, workflows |
| G3 | **Zoho CRM** | `list_leads`, `create_lead`, `list_contacts`, `get_lead` | Lead read back by id (last name + company) | OAuth window, token refresh, deals/quotes, bulk update, workflows, attachments. Optional `api_domain` (default `https://www.zohoapis.com`) |
| G3 | **Salesforce** | `query` (SELECT only), `create_lead`, `get_lead`, `get_record` | Lead read back by id (last name + company) | OAuth window, token refresh, update/delete, bulk API, reports, Chatter |
| G3 | **Asana** | `list_workspaces`, `list_projects`, `list_tasks`, `create_task`, `get_task` | Task read back by gid + name | OAuth window, comments, attachments, subtasks, update/delete |
| G3 | **Jira** | `search`, `create_issue`, `get_issue` | Issue read back by key + summary | OAuth window, transitions, comments, attachments, boards/sprints, update/delete |
| G3 | **GitHub** | `list_repos`, `list_issues`, `create_issue`, `get_issue` | Issue read back by repo + number + title | OAuth window, pull requests, comments, merge/delete, workflows, projects |
| G4 | **WhatsApp Business (Cloud API)** | `send_message`, `send_template`, `send_media` | **Unverifiable send**: Cloud API returns a message id but no read-back, so `verify` returns `state: "unknown"` | Webhook server for inbound messages, media upload/download, template management, status webhooks, pricing/limits UI |

Notes for G:

- **Fields.** `connect` takes a `token` for most services. Extra fields go as `key=value` pairs in the Connectors view EXTRA box (or in `args`): `shop` + `token` (Shopify), `store_url` + `consumer_key` + `consumer_secret` (WooCommerce), `client_id` + `client_secret` + optional `sandbox` (PayPal), `token` + `realm_id` + optional `base_url` (QuickBooks), `token` + optional `api_domain` (Zoho), `token` + `instance_url` (Salesforce), `base_url` + `email` + `token` (Jira), `token` + `phone_number_id` (WhatsApp Business). Select a row in Connectors to see its fields and help text. The token box fills `token`; Trello keeps its separate key box.
- **No OAuth sign-in window is built.** Every API connector expects an access token or key the user already has. Tokens with a short lifetime must be replaced by hand (only PayPal refreshes its own token with client credentials).
- **Google Docs and Google Sheets have no identity endpoint.** `connect` saves the token and says so; the token is checked on the first real document/sheet action.
- **Uploads are local-file based.** `upload_file` takes `local_path` (≤ 20 MB for Drive/Dropbox, ≤ 4 MB for OneDrive simple upload); `download_file` takes `local_path` to write to. Nothing is uploaded without the user's own action call, and the file name and size are checked on read-back.

## Browser connectors

| Connector | Transport | Level | What exists now | Missing / planned |
| --- | --- | --- | --- | --- |
| **WhatsApp** (personal) | Browser (Playwright) | **beta** | Persistent profile; open/search/start chat by name; read chat; send message through the real page (text verified in chat afterward); Send-button → Enter-key fallback; 28-state page classifier (logged out, QR, loading, chat list, chat open, search, rate limited, incoming call, call ringing/active/ended, etc.); `CallManager` start/answer/end/decline via page controls; pause/human takeover/hand-back/resync; recover; lease-friendly. | Official WhatsApp Business Cloud API adapter is separate (`whatsapp_business`, built, unverifiable sends). Two-way call audio routing is **not built**: calls can be started/answered/ended and TTS prompts spoken, but JARVIS cannot listen and reply on the line. Live page flows untested here. |
| **Telegram (personal)** | Browser | **shell** | Generic page open/read/type/click + takeover on web.telegram.org. | Chat-by-name send flow, calls, channels admin, scheduled sends. |
| **Instagram** | Browser | **shell** | Instagram Direct opens in its isolated profile; generic page tools + takeover. | Send DM, posts, comments, calls. |

## Earlier API connectors (Slack, Notion, Linear, Trello, Telegram Bot)

| Connector | Transport | Level | What exists now | Missing / planned |
| --- | --- | --- | --- | --- |
| **Telegram Bot** | Bot API | **built** | `send_message` via the user's bot token; `observe` via `getMe`. | Bot API has no independent read-back, so sends are reported as unverified. No chats listing/history. |
| **Slack** | API | **built** | Token connect via `auth.test`; list channels; read messages; send message; verify via channel history read-back; observe. | OAuth sign-in, search, files. |
| **Notion** | API | **built** | Token connect; search; read page; create page with content; verify created page by read-back. | OAuth sign-in, update/delete pages, databases UI. |
| **Linear** | API | **built** | Token connect (viewer); list teams; create issue; verify issue by read-back. | OAuth sign-in, search, updates/comments, workflow states. |
| **Trello** | API | **built** | Key + token connect (member); list boards/lists; read cards; create card; verify card by read-back. | OAuth sign-in, moves/updates/attachments. |

## Notes that apply to all connectors

- **Secrets only from the user.** API connector tokens are passed to `connectors.connect` once, kept in the sidecar's protected store (`connector-secrets.json`: DPAPI on Windows, mode-0600 fallback on Linux) and never returned to the UI. `providers.json` holds model-provider keys the same way.
- **One driver per account.** Use the lease (`connector:<id>` resources) so two agents never send input to the same account at once. The browser connector also uses per-tab locks.
- **Human takeover.** `take_over` stops AI input for that connector (`human` mode); `hand_back` re-observes before resuming. Actions made while paused or under human control are refused.
- **No stealth or anti-bot evasion.** "Human-like" means curved pointer paths, varied timing, reading pauses and read-before-click. That does not guarantee a site will accept automation.
- **Verification is three-state.** `connectors.verify` returns `verified`, `failed` or `unknown`. Writes are verified by reading the object back from the service. Sends with no read-back (Telegram Bot, WhatsApp Cloud API) are `unknown`; reads have no independent read-back either and are `unknown` unless a service-specific check exists.
- **Build level is deliberately blunt.** "built" here means fake-service unit tests pass (see `python/tests/test_connectors_g.py`). No live token was used in this workspace; every connector still needs real-account testing on Windows.
