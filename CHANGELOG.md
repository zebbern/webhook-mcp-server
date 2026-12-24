# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.0.1] - 2026-12-24

### Added

- `get_request` shows what custom actions did for the request: what each one printed (`custom_action_output`) and which ones failed (`custom_action_errors`). `export_webhook_data(format="json")` has the same for every request, in full
- `manage_custom_actions` reports saved actions with parameters that webhook.site cannot use as `unusable_actions`. `send_requests` points there when a URL answers with a 500, where webhook.site only says to contact its support
- `manage_custom_actions` reports saved actions that run even when their condition fails as `ignored_conditions`, for example after their condition was deleted or disabled
- Requests show the `note` that `update_request` set, also in the JSON export. Only the CSV export had it
- Custom action types that are newer than the reference, such as `google_sheets_find_row`, can be used. They go to webhook.site as they are, and when it does not know one, the answer names similar types
- `delete_all_requests` and `export_webhook_data` take `request_type`. A filtered delete reports how many requests it `matched`

### Changed

- `create_webhook`, `configure_webhook`, `get_webhook_info` and `list_webhooks` no longer have `requests_count`. webhook.site does not give the number there, so it was always `null`; `get_webhook_requests` returns it as `pagination.total`
- `mcp` is limited to versions below 3 and `httpx` below 1, so a new major version of either cannot break an installed server
- `server_status` and the README say that webhook.site may let an unverified IP address create only one URL a day without an API key

### Fixed

- A tool call with an argument the tool does not have is refused, with the closest real name, instead of running without it: `delete_all_requests(request_type="email")` used to delete everything and report success. Extra names that clients add on their own are still ignored: Gemini CLI's `wait_for_previous`, Cursor's `random_string`, names starting with an underscore, and whatever n8n before 2.5 sends along with its `toolCallId`. `delete_all_requests` ignores only the few names known to come from these clients
- Where a tool needs an id, a blank one or anything else that cannot be an id is refused and nothing is sent. webhook.site takes a delete without an id for "delete all", so `delete_request` with a `request_id` of `""` or `"#3"` removed every request and reported "Request deleted successfully"
- `delete_all_requests` refuses a blank filter and the text `null`, which used to delete everything, and reports a filter webhook.site cannot read (such as a date without a time), which used to delete nothing and report success
- Ids in upper case work in every tool. webhook.site finds next to nothing by them, and an action whose `condition` was given in upper case ran every time
- `wait_for_email` and `wait_for_request` no longer time out on something that arrived: an event announced before the API could show it was dropped, and a newer event of another type hid the ones below it. There is always one last look, up to two seconds after the timeout, and a rate limit neither ends a wait nor keeps one from starting
- `wait_for_email(return_existing=true)`, `wait_for_request` with a `request_type`, and `follow_email_link` find an email behind any number of newer events; they used to look at the newest 5 to 20 events of any kind
- A wait that times out says when a matching event was already there before it began, and how to get it
- A cancelled call cleans up after itself: `respond_to_next_request` turns `listen` off again, which used to stay on and keep every later caller waiting for ten seconds, and the waiting tools close their socket. Settings changed during `respond_to_next_request` are kept, and it says so when `listen` could not be set back
- `respond_to_next_request` and `update_request` report a delivered reply as delivered again: webhook.site changed the Set Response status codes in late October (now `2` delivered, `1` nobody waiting), so every delivered reply was reported as a failure
- `respond_to_next_request` answers a request that comes in while it is still connecting, and passes over emails, DNS lookups and requests whose caller has already gone
- `get_webhook_requests` returns the newest requests first; the API's own order is oldest first, so `limit=10` returned the ten oldest
- `since` returns the oldest new requests first in `search_requests` too, so `next_since` no longer skips matches that did not fit on the page. On an empty inbox `next_since` is `0` instead of `null`, so nothing that arrives before the next call is missed
- `next_since` no longer passes over requests from a burst. webhook.site can list a newer capture before an older one, so `get_webhook_requests` and `search_requests` take three seconds longer when the newest capture is less than two seconds old, and then return everything that was captured before the call
- `search_requests` with `request_type` and `query` returns only requests that match both; webhook.site reads the space between them as OR
- `get_request` on a URL that does not exist or has expired is an error. It used to be a success with "No requests found", like for a URL that is still empty. The same answer came after the newest request was deleted, even with older ones left; now the newest of those is returned
- `get_request(raw=true)` returns the raw body of the request it shows. While requests kept coming in, the body could be the one of the next request, or the call failed with a 404
- A raw body or download that is cut exactly at the limit says so. It was reported as complete
- `send_requests` to a URL that does not exist or has expired is an error, and so is a request that a `rate_limit` action of the URL blocked. All of them used to be reported as sent
- When a request gets no answer it can read, `send_requests` says that it may have arrived (`may_have_arrived`) and to look before sending it again. webhook.site stores the request in such a case, but a lost connection was reported as not sent, and a 502 as sent. An answer with a status from 400 on that someone gives through Set Response gets the same note, because webhook.site does not mark it
- `send_requests` waits long enough for a URL with `timeout=30`. Every request to one was reported as not sent, without a reason, although webhook.site had stored it
- A status below 200 is refused in `configure_webhook`, `respond_to_next_request`, `update_request` and `modify_response` actions, and so is a `modify_response` header with a blank in its name. webhook.site takes them but cannot send such an answer, so callers got a 502 or nothing
- Links to the web app (`https://webhook.site/#!/view/...`) and the `api_url` that the tools return are taken as a `webhook_token`
- `search_requests` gives `user_agent:curl` as its example. `headers.user-agent:curl` finds only requests whose header is exactly `curl`
- `export_webhook_data(format="csv")` counts requests. A body with line breaks used to count once per line, so 15 requests were reported as 57
- `export_webhook_data(format="csv")` says when `limit` left requests out, with their `total`. An export of the first 100 of 250 requests looked complete
- The CSV export says that `Array` under `custom_action_errors` does not mean that an action failed; webhook.site writes it for every request
- `update_request` with an unknown `request_id` says that this request was not found, instead of `Token "token" not found`
- `manage_custom_actions(action="update")` keeps the parameters you do not mention; changing only the `url` of an http action used to erase its method and headers. `null` removes a parameter, and an unknown `action_id` is a clear error
- `manage_custom_actions(action="test")` is no longer described as a dry run: it really runs the given action and every enabled saved action (a saved `send_email` sent its email)
- `manage_custom_actions(action="test")` with an unknown `action_id` is an error. webhook.site leaves out the given action then, runs the saved ones, and the result looked like a success
- `manage_custom_actions` refuses a `condition` that webhook.site would ignore: an unknown id, an action that is no condition, or a condition that is disabled, breaks (a `regex` without delimiters does), comes too late, can be skipped by a condition of its own or waits in another queue run. The action used to be saved and ran every time, which matters most for a `send_email` that only its condition keeps from answering itself
- `manage_custom_actions` and `manage_templates` refuse parameters that webhook.site saves but cannot use. After most of them the URL answered every request with a 500 and stored none, for example after `headers` of an `http` action as an object, or a row of `conditions` without `value`. Others did nothing without a word: a guard with `"action": "halt"` never stopped anything, and with `"mode": "any"` only the last row counted
- The reference for `condition` actions lists the 10 operators that work. It used to list 20, and with the other ten, such as `ex` and `true`, webhook.site breaks the condition, so what it guards runs every time
- The reference for custom actions says which settings are an object and which a list, and that every row of `conditions` needs a `value`. Its example for `random_number` was a list, which breaks the URL
- The reference says that `sftp_download`, `sftp_upload`, `ssh_run_command`, `dropbox_download_file` and `dropbox_get_link` need a provider, and that `webhook_get_requests` works. The first three are refused without a `provider_id`: webhook.site saves them, and then the URL answers every request with a 500 or the action fails each time. For SFTP with a user name and password it is `"password"`, as in webhook.site's own editor
- A `condition` action takes an empty `input` or `value`, to check whether something is empty. They were refused as missing
- Downloads and CSV exports get the same single retry after a dropped connection as other reads
- `server_status` reports a problem when webhook.site answers its check with an error such as a 503. It said "Server ready" and `authenticated: true`; the latter is `null` now, for not known
- The server tells clients its version, which was empty. Run from a source folder, it and `server_status` report the version of that code; `server_status` used to report the one of the last `pip install -e`
- After `pip install -e .` the `webhook-mcp-server` command runs the `server.py` of the source folder. It used to run a copy from the day of the installation; install once more to get rid of it
- `scripts/get_temp_email.py` runs without the package installed, and uses the code of its own source folder
- `docs/TOOLS.md` shows the right default for parameters with a fixed set of values

### Security

- Blanks and line breaks around `WEBHOOK_SITE_API_KEY` no longer count. With one of them every tool that sends the key failed and showed all of it in its answer, and `server_status` said that webhook.site is not reachable. A key that cannot be sent at all is named as the problem and not shown
- A small hostile email could freeze the server: 4.5 KB of unclosed `<a` tags took 20 seconds to parse, more took minutes. Every pattern that runs on a body is now linear, and an oversized numeric entity no longer makes an email unreadable
- `download_request_file` sent your API key to Amazon S3, where webhook.site redirects attachment downloads. The key now stays with webhook.site
- Password-reset and magic links opened by `follow_email_link` no longer end up in the MCP client's log files

## [3.0.0] - 2026-09-03

Full coverage of the documented webhook.site API. With `WEBHOOK_SITE_API_KEY` set you get what your plan pays for; without it everything still works on anonymous URLs.

### Added

- `list_webhooks`, `configure_webhook` (all token settings: `listen`, `request_limit`, `actions`, `clone_from`, `group_id`, alias, expiry), `get_request` (latest or by id, `raw`), `update_request` (notes, dynamic responses), `download_request_file`
- `manage_custom_actions` (list / create / update / delete / test / execute), `manage_schedules` (incl. run-now and logs), `manage_global_variables`, `manage_groups`, `manage_templates`, `manage_databases` (incl. SQL query), `manage_users`
- `export_webhook_data` pages through the requests list (the API caps a page at 100) and can return the account's CSV export
- `wait_for_request` / `wait_for_email` listen on `ws.webhook.site` (socket.io) and fall back to polling; results carry `source`
- Emails expose `sender`, `checks` (spam, virus, SPF, DKIM, DMARC), `email_truncated` and `attachments`; list results carry `pagination`
- MCP tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`) on every tool
- `WEBHOOK_SITE_DEFAULT_EXPIRY` for operators who want new URLs to auto-expire
- `live_auth` test tier that runs the real sign-up flow (create URL, send a verification-style email through a Custom Action, `wait_for_email`, `follow_email_link`) when `WEBHOOK_SITE_API_KEY` is set
- `FOLLOW_EMAIL_LINK_ALLOW_HOSTS`: operator-configured hosts, `*.suffixes`, IPs or networks that `follow_email_link` may open although they are local or private (for testing your own sign-up flow on `localhost` or an intranet)
- `follow_email_link` honours `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY`; proxied targets are checked before the request since the proxy makes the connection
- `follow_email_link` reports a redirect refused after a completed public hop as `blocked_redirect`, with that hop's status, instead of failing the whole call
- `manage_custom_actions(action="script_reference")`: every WebhookScript function with its signature and summary, generated from the docs and checked name-by-name against the live engine (two documented names do not exist there), plus language notes (`var()` is required, strict typing, regex literals)
- Action-type reference corrections found in the frontend bundle and confirmed live: `set_variable` modes `math` and `random_number`, `conditions` operators `regex`/`nex`/`null`/`nnull` (the singular `condition` rejects them), `text_map` operator codes, `database` type `whdb` with `db_id`, the editor's no-queue types
- Custom actions carry a `name`; updates keep it (the API drops it on a bare PUT). Schedules accept `require_cert_expiry` (days before the HTTPS certificate expires)
- Every `webhook_token` accepts an alias, a pasted `https://webhook.site/...` URL, the subdomain form, the inbox address or the DNSHook name; aliases resolve through `GET /token/{alias}` (works live although the docs say otherwise)
- `configure_webhook` on an aliased token returns `alias_cache_note`: webhook.site serves the previous settings on the alias URL for about two minutes after a change (measured), the UUID URL updates at once
- `since` / `next_since` on `get_webhook_requests` and `search_requests`: a `sorting` cursor that returns only what arrived after the previous call, without paging or de-duplicating
- `configure_webhook(alias="")` removes an alias; `get_webhook_info` returns `force_status_url` (`https://webhook.site/{token}/{status}` answers with that status); `search_requests` documents exclusion (`-method:GET`), `_exists_:`, `note:` and geo fields

### Changed

- The HTTP client expires idle keep-alive connections after 4 s and retries idempotent calls once after a dropped connection (webhook.site closes idle connections after a few seconds)

- Documentation consolidated under `docs/`: generated tool reference and README tables, verified webhook.site notes, testing and releasing guides; the stale publishing guide and manual test scripts are gone
- Email addresses use the current `{token}@emailhook.site` domain (the old `email.webhook.site` form still delivers)
- `request_limit` is no longer capped client-side at 10000; the API enforces the plan's ceiling (up to 100000 on Enterprise)
- Tool merges (no capability removed): `create_webhook_with_config` + `update_webhook` -> `configure_webhook`; `get_webhook_url` + `get_webhook_dns` -> fields of `get_webhook_info`; `get_latest_request` -> `get_request`; `send_to_webhook` + `send_multiple_requests` -> `send_requests`; `generate_ssrf_payload` + `generate_xss_callback` + `generate_canary_token` -> `generate_oob_payloads`
- Tokens created with an API key are permanent by default (pass `expiry` or set `WEBHOOK_SITE_DEFAULT_EXPIRY` to change that)
- The HTTP client now raises `WebhookApiError` on failed DELETEs like every other verb, and every API error carries webhook.site's own validation message
- `configure_webhook` on an existing token no longer wipes the other settings: `PUT /token/{id}` replaces them, so a 2.x `update_webhook(cors=true)` silently reset the canned status, body and timeout. The current settings are merged in first
- Verified against the live API rather than the docs: notes and Set Response live on `/request/{id}` (singular); updates of actions, schedules, templates, global variables, databases and users send the full record because the API replaces it (a value-only variable update would have wiped its name); `run-now` answers with a redirect; `check_for_callbacks` matches the identifier anywhere in the captured request, not only in the body
- `scripts/live_tool_check.py` drives the real server over stdio and exercises all 28 tools against the live API
- `respond_to_next_request`: hold the next request and answer it with a chosen status, headers and body, the mechanism `whcli forward` uses (token `listen` set by PUT, socket listener, Set Response on the event). Verified live: the waiting caller received the reply in 0.2 s. `listen` is silently ignored by `POST /token`, so `configure_webhook` now applies it with a follow-up PUT
- Found by mapping the web app rather than the docs: `manage_queues` (Queue Profiles at `/queues`, with `queue_id` on custom actions), the `description` field on `configure_webhook`, and the live `GET /variables` names merged into the variables reference. Error log, providers, domains, API keys, notifications, roles and the form builder need a browser session and are not exposed
- `docs/TOOLS.md`, generated from the server's own catalogue (`scripts/gen_tool_docs.py`); CI fails when it or the README tool tables drift
- Real-socket tests for `follow_email_link` against a local web server and a local HTTP proxy (allowlist, `HTTP_PROXY`, `NO_PROXY`), no mocks involved
- `server_status` diagnostics tool (key, account, plan, socket, env, problems in plain words)
- Rate limits: a 429 with a short `Retry-After` is waited out and retried once (`WEBHOOK_MCP_RATE_LIMIT_MAX_WAIT`, default 15 s); longer waits are reported with the exact wait instead of hanging. A socket dropped mid-wait switches the wait tools to fast polling
- Recorded-truth tests: `scripts/live_tool_check.py --record` captures every real HTTP exchange and tool result; `tests/test_replay_recordings.py` replays them through the real service code offline and expects the recorded results, so offline CI asserts on what webhook.site actually returned
- Built-in Custom Action reference: `manage_custom_actions(action="types")` lists 63 action types (two of them, `mock` and `validate_json`, exist live but are missing from the API docs) with parameters, live-verified status and a working example; `action="variables"` lists the `$request.*$` variables checked live. Required parameters are validated before the API is called, including three the docs call optional but the API insists on. Regenerate with `scripts/gen_action_types.py` and re-verify with `scripts/verify_action_types.py`
- Catalog token budget raised to 10000 for the 31-tool catalog
- New dependency: `python-socketio[asyncio_client]`

### Fixed

- `follow_email_link` now connects to the address it vetted (no DNS rebinding), also blocks cloud metadata and NAT64 / IPv4-mapped private addresses, resolves hosts without blocking the event loop, treats a 3xx without `Location` as the final page, rejects `javascript:` and other non-http redirects cleanly, and reports the ranked `auth_links` it chose from. When an environment proxy applies, the target is checked with the resolver before the request, because the proxy makes the connection and pinning cannot apply
- `follow_email_link` picks the email that contains `url=`, or the newest email with a verify / confirm / magic link, instead of the newest email with any login link
- Link extraction ignores the raw quoted-printable message when decoded text or HTML exists, decodes `&amp;` in hrefs (but leaves `&region=`-style query strings alone), handles IPv6-literal URLs, ranks verify / confirm links and "Verify your email" anchor text ahead of login links, and never returns unsubscribe or asset links as `auth_links`
- `verification_codes` understands "code is 512930", "code: 123 456", "G-847291 is your code" and "847291 is your code", ignores zip / promo / sort codes and order numbers, and no longer lists CSS colours ahead of the real OTP; markup stripping is linear on hostile input

## [2.2.2] - 2026-08-16

### Added

- `follow_email_link` opens a verify / magic / reset URL already captured in the inbox
- `wait_for_email` and `extract_links_from_request` now return `verification_codes` (OTP)
- CI budget: the MCP tool catalog must stay under 5000 tokens

### Changed

- List and wait tools omit HTML and truncate bodies; use `export_webhook_data` for the full dump
- Default MCP install configs no longer mention an API key

## [2.2.1] - 2026-08-16

### Changed

- Tool descriptions now say when to use each tool, including the sign-up / verify / magic-link / password-reset email flow
- README install examples pin `uvx webhook-mcp-server==2.2.1` so clients do not keep 2.1.3

## [2.2.0] - 2026-08-16

### Changed

- Migrated the MCP entry point to Python SDK 2.0 `MCPServer` with typed `@mcp.tool()` handlers
- Reuse one HTTP client for the process lifetime and read `WEBHOOK_SITE_API_KEY` from the environment
- `wait_for_request` and `wait_for_email` now wait for **new** events by default (add `return_existing=true` for the old behavior)
- SSRF output is split into `callback_payloads` and `local_bypass_examples`
- Require `mcp>=2.0.0`

### Fixed

- Server failed to start on MCP SDK 2.0 (`Server.list_tools` removed)
- `ToolResult.to_json()` crashed when `data` was `None`
- Token UUID validation was skipped on several tools, including `get_webhook_dns`
- Tests called async `get_url` / `get_email` / `get_dns` without `await`

### Added

- Offline unit tests and a GitHub Actions test workflow
- Official `server.json` for the MCP Registry
- Cursor MCP config and authorized-use notes in the README

## [2.1.3] - 2026-01-27

### Changed

- **Smart waiting**: `wait_for_email` and `wait_for_request` now check for existing items first
  - Returns immediately if matching email/request already exists (with `"waited": false`)
  - Only polls if nothing exists yet
  - Eliminates unnecessary 60-120 second waits when emails arrive before the wait call
- Updated docstrings to document smart behavior

## [2.1.2] - 2026-01-26

### Removed

- Removed `clone_webhook` tool due to webhook.site API compatibility issues (24 → 23 tools)

### Changed

- Updated README and badges to reflect 23 tools

## [2.1.1] - 2026-01-26

### Fixed

- Fixed `clone_webhook` bug - was incorrectly calling `.raise_for_status()` on dict instead of Response object

## [2.1.0] - 2026-01-26

### Added

- **3 New Tools** (21 → 24 total):
  - `send_multiple_requests` - Send batch of requests for load testing
  - `clone_webhook` - Copy webhook with all settings to a new token
  - `export_webhook_data` - Export all requests to JSON format
- `post_raw()` method in HTTP client for absolute URLs

### Changed

- Updated README badge (21 → 24 tools)
- Added "Batch & Utility" tools section to README

## [2.0.7] - 2026-01-26

### Changed

- Complete README rewrite with professional MCP-focused structure
- Updated tool count badge (16 → 21)
- Added natural language examples and use cases
- Improved documentation with JSON response examples

## [2.0.6] - 2026-01-26

### Removed

- Removed 5 redundant script/test files (~800 lines)
- Removed unused `get_http_client()` function
- Removed unused `sanitize_identifier()` function
- Removed unused `WebhookInfo` class
- Removed unused `WebhookRequest` class
- Cleaned up unused imports across 5 files

### Added

- `LICENSE` file (MIT)
- `CHANGELOG.md` (this file)
- Improvement plan documentation

## [2.0.5] - 2026-01-26

### Fixed

- Console script wrapper for proper uvx execution
- Entry point configuration for MCP server

## [2.0.4] - 2026-01-26

### Fixed

- F-string syntax error in request service

## [2.0.3] - 2026-01-26

### Fixed

- uvx compatibility for MCP server startup
- Module path resolution issues

## [2.0.2] - 2026-01-26

### Fixed

- Syntax error in request_service.py
- Import organization issues

## [2.0.1] - 2026-01-26

### Fixed

- Package structure and imports
- Build configuration

## [2.0.0] - 2026-01-25

### Added

- Complete rewrite with 21 MCP tools
- Webhook management tools (create, configure, update, delete)
- Request management tools (list, search, delete)
- Bug bounty payload generators (SSRF, XSS, canary tokens)
- Email and DNS endpoint support
- Real-time request waiting with SSE
- Link extraction from captured requests
- Comprehensive validation and error handling
- Async HTTP client with proper connection management
- Structured logging with configurable levels

### Changed

- Migrated to MCP SDK 1.0.0
- Improved code architecture with service layer pattern
- Enhanced type hints throughout codebase

## [1.0.0] - 2026-01-24

### Added

- Initial release with basic webhook.site integration
- Core webhook creation and management
- Request capture and retrieval

[Unreleased]: https://github.com/zebbern/webhook-mcp-server/compare/v3.0.1...HEAD
[3.0.1]: https://github.com/zebbern/webhook-mcp-server/compare/v3.0.0...v3.0.1
[3.0.0]: https://github.com/zebbern/webhook-mcp-server/compare/v2.2.2...v3.0.0
[2.2.2]: https://github.com/zebbern/webhook-mcp-server/compare/v2.2.1...v2.2.2
[2.2.1]: https://github.com/zebbern/webhook-mcp-server/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/zebbern/webhook-mcp-server/compare/v2.1.3...v2.2.0
[2.1.3]: https://github.com/zebbern/webhook-mcp-server/compare/v2.1.2...v2.1.3
[2.1.2]: https://github.com/zebbern/webhook-mcp-server/compare/v2.1.1...v2.1.2
[2.1.1]: https://github.com/zebbern/webhook-mcp-server/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.7...v2.1.0
[2.0.7]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.6...v2.0.7
[2.0.6]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.5...v2.0.6
[2.0.5]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.4...v2.0.5
[2.0.4]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.3...v2.0.4
[2.0.3]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.2...v2.0.3
[2.0.2]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/zebbern/webhook-mcp-server/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/zebbern/webhook-mcp-server/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/zebbern/webhook-mcp-server/releases/tag/v1.0.0
