# webhook.site behaviour this server relies on

Everything here was observed against the live API on a Pro account (2026-09-03/04, later findings carry their date), not taken from the docs. Where the official docs say something else, that is noted. The code comments and `CHANGELOG.md` reference these facts; when the platform changes, `scripts/live_tool_check.py` is what notices.

## Tokens (URLs)

- `PUT /token/{id}` replaces the whole record. A body with only `alias` resets status, content, timeout and CORS. The server reads the token first and merges every update (same for actions, schedules, templates, variables, databases, users).
- `POST /token` ignores `listen`; only `PUT` sets it. `configure_webhook` sends a follow-up `PUT` when a new token asks for `listen`.
- With an API key, tokens are permanent (`premium: true`). `expiry` (max 604800 s) is optional; `WEBHOOK_SITE_DEFAULT_EXPIRY` sets a default. An expired URL goes on capturing until webhook.site removes it, within about a minute; then the API and the capture URL answer 404, as for one that never existed (2026-12-23).
- `description` is accepted and returned although the API reference does not list it.
- `request_limit` above 10000 is accepted where the plan allows it (20000 worked on Pro; Enterprise goes to 100000). The client no longer caps it at 10000.
- `alias: null` on `PUT` removes an alias (`configure_webhook(alias="")`). Aliases are 3-32 letters, digits, `-` or `_`.
- `GET /token/{alias}` returns the token although the docs say aliases are not accepted in API URLs. Sub-resource paths such as `/token/{alias}/requests` do 404, so every tool resolves an alias to the UUID once and uses the UUID from then on.
- Ids count in lower case only. With a token in upper case `GET /token/{ID}`, `clone_from` and the capture URLs work, but `PUT`, `DELETE` and every path below it answer 404 `Token "token" not found`, and the socket announces nothing. Requests and actions are not found either, an attachment leads to a missing file on S3, and a `condition` in upper case is ignored like any other unknown one (2026-12-23). The tools turn every id they are given into lower case.
- Alias lookups are cached by webhook.site for about 120 s. After a settings change, the alias URL keeps answering with the previous settings until that cache expires; the UUID URL reflects the change immediately. `configure_webhook` reports this as `alias_cache_note`.
- Capture forms that all work: `https://webhook.site/{id}[/any/path]`, `https://{id}.webhook.site`, and `https://webhook.site/{id}/{status}`, which forces that response status (`force_status_url` in `get_webhook_info`).
- A capture URL that takes a request answers with the headers `X-Request-Id` and `X-Token-Id`, whatever status it or its actions are set to answer, and also when nothing is stored. They are missing on the 404 of a URL that does not exist or was deleted, and on the 429 of a request that a `rate_limit` action blocked (2026-12-23). `send_requests` counts a request as sent only with that header.
- Without a key, `POST /token` answers 403 "this IP address can create 1 URL(s) per day" after the first one, with a link to verify the address (2026-12-22).
- `POST /token` is rate limited (the docs say 10/min free, 60/min paid). A 429 with `Retry-After` up to `WEBHOOK_MCP_RATE_LIMIT_MAX_WAIT` seconds is waited out once.

## Requests and search

- The list endpoint pages at most 100 items and reports `is_last_page`; `export_webhook_data` pages through it. The account-level CSV export is limited to 3 calls per minute and answers 429 with `Retry-After`.
- `/request/latest` can 404 for one or two seconds after a capture; `get_request` retries once.
- `/request/latest` also answers 404 when there is nothing to show, and the message says why: `Request not found` for a URL that got nothing yet, `Token "<id>" not found` for one that does not exist, was deleted or has expired, and `Request "<uuid>" not found` after the newest request was deleted. The last one stays until the next capture, even with older requests left. The list has no such gap: 200 with what there is, or 404 for an unknown URL. So after a 404 `get_request` asks the list. Of requests that come in together (0.1 ms apart) `latest` can be another one than the first in the list (2026-12-23).
- In the CSV export a field with a line break or a quote stands in quotes, with every quote in it doubled, so one request can take many lines. Bodies are complete (300 KB came back whole) and keep their NUL bytes. A URL without requests exports a single line break (2026-12-23).
- Notes go to the singular path `PUT /token/{id}/request/{rid}`; the plural path in the docs answers 404 `Token "token" not found`, whatever is wrong. Notes are capped at 10000 characters. A note shows up in the request and the list after about a second (2026-12-23).
- Set Response (`PUT /token/{id}/request/{rid}/response`, base64 body) returns `{"status": 2}` when it reached a waiting caller and `1` when nobody was waiting: never held, already answered, an email or DNS lookup, or an unknown request id (2026-12-22/23). Until late October 2026 the same answers were `3` and `2`, and a request was only held while a socket listener was subscribed; now `listen > 0` is enough. `respond_to_next_request` does the whole flow.
- The search language accepts exclusion (`-method:GET`), `_exists_:field`, `note:`, geo fields (`country_code:DE`), date ranges (`created_at:[now-1h TO now]`) and the `sorting` field: `sorting:>N` returns exactly the requests created after the one with `sorting` N. `date_from` / `date_to` take date expressions such as `now-7d`.
- Bare terms are joined with OR: `type:web alpha` returns every web request (2026-12-22). Combine filters with an explicit `AND` and parentheses: `type:web AND (alpha)`. An empty group, `type:web AND ( )`, is a 400.
- `sorting:>0` matches everything, so `0` is the cursor of an inbox that is still empty (2026-12-22). `sorting:<=N` works too, and `AND` combines the two (2026-12-23). A page after the last one has no rows but still says the `total`.
- Without a `sorting` parameter the list is oldest first. Every call here that reads events from the list sends it.
- An unreadable query or date (`date_to=2020-01-01` lacks the time) is a 400 "Invalid query" on the list, but the bulk `DELETE /token/{id}/request` answers 200 `{"status": true}` and removes nothing. A blank `query=` on that DELETE removes everything. `delete_all_requests` therefore refuses blanks and asks the list endpoint first.
- `DELETE /token/{id}/request/`, a single delete with an empty id, is that bulk DELETE: 200, and every request is gone (2026-12-23). The same goes out for an id like `#3` or `?`, which httpx cuts off the path. The client refuses to send anything that cannot be an id.
- A capture takes 0.2 to 1.5 s to appear in the list (half of 100 web requests within 0.7 s; emails and DNS lookups take about 0.9 s), with or without a `type:` query, and can answer 404 by id for about as long (2026-12-23). The socket announces it earlier, with nothing but its uuid. One empty answer right after a capture proves nothing; the wait tools keep looking.
- Captures do not appear in the order they were made. In 10 of 24 bursts (ten web requests, 0.12 s apart) the list showed a newer one up to 0.7 s before an older one, and the types overtake each other as well (2026-12-23). A `since` cursor taken in between skips the older one for good. So a listing whose newest capture is younger than two seconds waits three, and then lists what was made before the call: walking an inbox through 20 such bursts lost 5 of 200 requests without that wait, and none with it.
- The `Date` response header is the clock that `sorting` and `created_at` go by, in whole seconds, also on a 429 (2026-12-23). The local clock may be off.
- With a key the list endpoint allows 120 calls per minute for the whole account (`x-ratelimit-limit`), then answers 429 with `Retry-After`. Reading one event by id, `/request/latest` and `GET /token/{id}` kept answering meanwhile (2026-12-22), so a waiting tool still delivers what the socket announces.
- `request.sorting` (microsecond timestamp) is also a Custom Action variable.
- Requests dropped by Don't Save, Rate Limit or a failed Basic Auth never appear in the API.
- DNSHook lookups arrive with `type: dns` and the record type in `method`; every subdomain of `{id}.dnshook.site` is captured.

## Email

- The mail domain is `{id}@emailhook.site` (verified delivering); `{id}@email.webhook.site` still works.
- Email objects carry `sender`, `checks` (spam, virus, spf, dkim, dmarc), `destinations`, `email_truncated`, `files` and a `text_content` derived from the HTML: bold and italic leave no marks, table rows become lines, and links become `[label](url)` (2026-12-22).

## Custom Actions

- 63 action types; each was run through `test-action` for real (`utils/action_types.json`, `manage_custom_actions(action="types")`). `test-action` needs `order`; with `action_id` it tests against a saved action without changing it, contrary to the docs.
- `test-action` is not a dry run. It runs the given action and every enabled saved action of the token for real, even with `actions: false`: a saved `http` action sent its request and a saved `send_email` delivered its mail (2026-12-22). With `action_id` the given action takes the place of that saved one; the given action itself is never saved. An `action_id` that is none of the saved ones is passed over: the given action does not run, the saved ones do, and the answer is `success: true` (2026-12-23).
- Actions run, and are listed, by `order`, and those of the same order by uuid (2026-12-23).
- `condition` takes any uuid. The action waits for it only if it is a `condition` or `conditions` action that has decided before the action's turn. Otherwise the action runs every time, without a word: when the id is unknown or belongs to another URL, when that action is of another type, disabled, later in the order, queued while this one is not or has another `delay` (the queue profile does not matter), breaks with an error, or was itself skipped by a condition. Deleting a condition leaves its id in the actions behind it, so they run from then on. A `PUT` with `""`, `null` or no `condition` removes it, and `clone_from` points the copied actions to the copied condition (2026-12-23). `manage_custom_actions` refuses such a condition, and reports the saved actions that have one as `ignored_conditions`.
- `PUT` replaces `parameters` as a whole: what the body leaves out, or sends as `null`, is gone. Parameters that do not belong to the action's type are dropped. An action without parameters comes back with `[]`, not `{}`.
- Actions have a `name`. A `PUT` without it clears the name, so updates merge it in.
- Actions also run on incoming emails. A `send_email` action to the token's own inbox loops unless a `condition` on `$request.type$` guards it (37 emails in a minute, seen).
- Outbound actions (`http`, `send_request`, `slack_send_message`, schedules) pointed at a webhook.site URL are detected as recursion, disabled, and the account owner gets an email.
- `execute` re-runs all saved actions on a request and overwrites the stored output; `error_notifications` defaults to off.
- Every request, also in the list, carries `custom_action_output`, the lines each action printed as `{action id: [lines]}` (`[]` when none ran), and `custom_action_errors`, the ids of the actions that failed. The reason is the last line of such an action. All lines are kept, each cut at 2,000 characters from a script and at 10,000 from a `log`. An `extract_jsonpath` on a body that is not JSON does not count as failed, it only prints the error. A queued action that has run usually leaves nothing but its own lines. The CSV export has the lines in a column per action, and for the errors just the word `Array`, also when none failed (2026-12-23).
- `conditions` (plural) knows the operators `regex` (with `/delimiters/`), `nex`, `null`, `nnull` on top of the documented twenty. The singular `condition` knows ten: `eq`, `neq`, `sw`, `ew`, `ct`, `nct`, `gt`, `gte`, `lt`, `lte`. On the ten others from the docs it breaks with "Unknown operator" as well, although the API saves them (2026-12-23). The operator maps come from the frontend bundle (`actionConditionOperators`).
- The API takes any `operator`, `mode` and `action` for a condition. An unknown operator never matches in `conditions` and `text_map`, an unknown `mode` such as `any` means `all`, and an unknown `action` such as `halt` never stops. `true` and `false` test the value of a `$variable$` (`0`, empty text and JSON `false` are false), and call plain text and unknown variables true. `null` and `nnull` test for JSON `null`; `nnull` matches only with the bare variable name, `name` instead of `$name$` (2026-12-23).
- The API saves action parameters in any form, and with most wrong ones the URL is broken from then on: it answers every request with a 500 ("Internal Error. Contact Webhook.site Support.", no `X-Request-Id`) and stores none of them. Seen on 2026-12-23 for:
  - an object or a list where text belongs, in 106 of 134 tries over 23 action types, such as `headers` of `http` and `modify_response` (they are lines of `Name: value`)
  - `conditions`, `mappings`, `replacements`, `multipart` or `urlencoded` that are no list of objects; a `conditions` row without `value` (also with `ex`, which does not use it, `""` will do) or without `operator`; a `mappings` row without `from`
  - `period` of `rate_limit`, `max` of `webhook_get_requests` or `retry.delay` of `http` that is no number, and a `$variable$` is none; other text for `retry.retries` or `random.length`, where a `$variable$` counts as 0
  - `random_number` as a list, without `from` or `to`, or with the higher one first
- Other wrong parameters are passed over without a word: a list for `random` or `date`, text for `auth` or `retry`, a `replacements` row without `from` or `to`, an unknown `date.format` (the result is ISO 8601, and so it is for `user` with a `user_format`). With text for `count` a `rate_limit` never applies, a `$variable$` works. `status` of `modify_response` needs a number in front, or the default status is sent (2026-12-23).
- An action with a `provider_id` that does not exist breaks the URL as well: it answers every request with a 404 "Entity not found" and stores none (with `dropbox_download_file` and `dropbox_get_link` only the action fails). `sftp_download` and `sftp_upload` without `provider_id`, which the docs call optional, do it with a 500, and so does a `rabbitmq_get` while its host cannot be reached (2026-12-23).
- `/templates` checks what `/actions` does not: whether a parameter is a text, a list or an object. Of 233 parameters it agreed with the reference on all but `delay` of `sleep`, which it does not check. It refuses the mode `random_number`, but saves a `conditions` row without `value`, which breaks each URL that includes the template (2026-12-23). `manage_custom_actions` and `manage_templates` refuse parameters that webhook.site cannot use, and `list`, `update` and `delete` of `manage_custom_actions` name the saved actions that have some in `unusable_actions`.
- `condition` compares with an empty text: `value: ""` asks whether the input is empty. Elsewhere the API calls a required parameter that is empty missing (2026-12-23).
- `set_variable` has modes `text`, `random`, `random_number`, `date` and `math` (`round(1 + 2.5, 0)` set 4). The settings `random`, `random_number` and `date` are one object each; the docs write `random.*.length`, webhook.site itself says `random.length`.
- `text_map` uses the condition operator codes (`ew`, `ct`, ...), not their spelled-out names.
- `database` accepts `type: whdb` with `db_id` (a Webhook.site Database) and always wants `params` (`[]` when unused).
- `POST /databases/{id}/query` binds `?` (list) and `:name` (object) `params`. It is PostgreSQL, so a bare placeholder in a select list needs a cast: `select ?::text`. `$1` is accepted and comes back `null` (2026-12-22).
- `send_request` is legacy (the editor no longer offers it). The editor refuses `queue` on `modify_response`, `dont_save` and `rate_limit`; the API accepts it.
- Queue Profiles live at `/queues` (not in the API docs): `name`, `amount`, `duration`, `expiry`, `delay`; `GET /queues/{id}` 404s, the list is the source. Actions reference one through `queue_id`.
- Schedules accept `require_cert_expiry` (days) in addition to the documented fields; `run-now` answers 302.
- `GET /variables` (undocumented) lists the base variable names the platform defines.

## WebhookScript

- `manage_custom_actions(action="script_reference")` lists 138 functions generated from the docs, each called on the live engine by `scripts/verify_webhookscript.py`. The documented `base64_urlencode` and `number_length` do not exist; `base64url_encode`, `get`, `get_variable` and `length` exist although undocumented.
- Custom Action variables are not substituted inside a script: use `var('request.content')`. Arithmetic is strictly typed (`5 + "4"` errors).

## Connections and limits

- webhook.site drops idle keep-alive connections after a few seconds; reusing one fails with "Server disconnected without sending a response". The client expires idle connections after 4 s and retries idempotent calls (GET, HEAD, PUT, DELETE) once. POST is never replayed.
- The real-time socket at `ws.webhook.site` accepts Engine.IO 3 and 4; channel `private-token.{id}`, event `request.created` (emails and DNS included). The waiting tools fall back to polling when it drops.
- Requests to a capture URL are stored with their headers, so the server never sends the `Api-Key` header there.
- An attachment download answers 302 to a signed URL on Amazon S3 (`webhook-email.s3.dualstack.eu-west-1.amazonaws.com`, 2026-12-22). httpx keeps custom headers on such a redirect, so the client drops `Api-Key` whenever a request leaves webhook.site.

## Only in the web app (no API)

Error log, providers (OAuth and credentials for actions), custom domains, API key management, notification settings, roles, share links and the form builder. `manage_users` cannot create API keys.
