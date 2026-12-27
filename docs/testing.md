# Testing

The rule behind every layer: a test is only valid if its expectation was checked against real webhook.site behaviour. Mocks whose shapes someone imagined do not count. That gives four layers, from cheapest to most real.

Live tests are ordinary use of webhook.site, not an attack on it. Never make it answer with a server error (500, 502) on purpose and never sweep it with malformed input: the people who run it have to look into such errors. What wrong parameters do is written down in [webhook-site-notes.md](webhook-site-notes.md) and covered by offline tests.

## 1. Offline suite (CI on every push)

```bash
pip install -e ".[dev]"
pytest -m "not live and not live_auth"
```

Unit tests plus the **replay tests**: `tests/test_replay_recordings.py` feeds the recorded HTTP exchanges from a real run through the current code and expects the same requests to be sent and the same tool results to come out. A mismatch means a regression or a platform change, never a guess. After a deliberate change to a request, record again. Nothing here reaches webhook.site: respx answers for it, and `tests/conftest.py` fails a test that would open a socket to it.

The suite takes about a minute. `tests/conftest.py` loads the trusted certificates once for the whole run; when every httpx client loaded them itself, it took 5 to 27 minutes on Windows.

`tests/test_docs_current.py` fails when `docs/TOOLS.md` or the README tool tables are stale (`python scripts/gen_tool_docs.py` regenerates both) or when the badge count is wrong.

## 2. Live tool check (needs an API key)

```bash
WEBHOOK_SITE_API_KEY=... python scripts/live_tool_check.py --record tests/recordings/live
```

Drives `server.py` over stdio like a real client, calls every tool, verifies effects (the alias answers, the email arrived, the held request got the mocked response), deletes everything it created, and refreshes the recordings. Run it after any change to a service or tool, then run the offline suite so the replay matches. `.github/workflows/live-check.yml` runs it nightly together with the `live_auth` tier, tries again once after a failure, and opens an issue when that fails too.

Recordings (`tests/recordings/`):

| File | Produced by | Used by |
| --- | --- | --- |
| `live/http.jsonl` | the live tool check (every HTTP exchange, tagged with the tool call that caused it) | replay tests |
| `live/tools.json` | the same run (every tool call with arguments and result) | replay tests |
| `action_types_live.json` | `scripts/verify_action_types.py` | `utils/action_types.json` (`verified` blocks) |

Recordings are public, so `utils/recorder.py` replaces personal data before it is written:

- Mailboxes become `userxxx@example.com`-style addresses and public IPs `203.0.113.10` or `2001:db8:1111`, at their original length so truncated previews replay identically.
- Where the recording was made becomes `City`, `Region`, `Country`, `ZZ` and `Example Network` (64496), also inside CSV exports and in the variables that custom actions make (`req.0.city`).
- The account's users become user `1001` named `Recorded User`, its team `2002`, and their dates the first of January 2026.
- The active API key becomes `00000000-0000-4000-8000-0000000000ee`.

Whatever was on the account before the run is left out, and every token in the recordings was deleted when it ended.

## 3. Live pytest tiers

```bash
pytest -m live -rs     # basics; uses WEBHOOK_SITE_API_KEY when set, else anonymous URLs
pytest -m live_auth    # needs WEBHOOK_SITE_API_KEY: real sign-up flow, socket wait, account listing
```

Without a key webhook.site lets an unverified IP address create one URL a day, so `pytest -m live` skips most tests then; `-rs` prints why.

The `live_auth` job in `.github/workflows/test.yml` runs on pushes when the `WEBHOOK_SITE_API_KEY` secret exists.

## 4. Reference verification scripts

| Script | What it does |
| --- | --- |
| `scripts/gen_action_types.py <docs>/api/action-types.md` | regenerates `utils/action_types.json` from the docs; `LIVE_ADDITIONS` holds what the docs miss |
| `scripts/verify_action_types.py` | runs every action type through `test-action`; writes the `verified` blocks (never hand-edit them). `rabbitmq_get` answers with a 500, so run it only when the reference has to change |
| `scripts/gen_webhookscript.py <docs>/webhookscript` | regenerates `utils/webhookscript.json` |
| `scripts/verify_webhookscript.py` | calls every WebhookScript function name on the live engine |

## 5. Model evals (release testing only)

`evals/prompts/*.jsonl` holds 46 plain-language prompts with expectations (tools that must be called in order, alternatives, forbidden tools, argument regexes). `evals/run_evals.py` runs each in a headless `claude -p` session with only this server attached, real API calls included, and scores the trace.

```bash
WEBHOOK_SITE_API_KEY=... python evals/run_evals.py            # everything
python evals/run_evals.py --group actions                       # one group
python evals/run_evals.py --only create-03,action-02            # specific prompts
python evals/run_evals.py --model claude-sonnet-4-5             # another model
```

Results land in `evals/results/<timestamp>.md`. Each prompt is capped at 5 USD (`--budget`); the first turn alone costs about 0.7 USD on large models because the tool catalogue is cached, so a lower cap ends the session before any tool call. Webhooks the model created are deleted afterwards; schedules, groups, templates and variables named in the prompts may need deleting in the Control Panel.

A failing prompt usually means a tool description misled the model. Fix the wording, not the prompt. Evals cost real money and create real resources: run them for releases and after description changes, never as routine verification.

## Account safety for local runs

- Put the key in `.env.local` at the repo root as `WEBHOOK_SITE_API_KEY="..."`. The file is gitignored. Never print it, never read it from tests; export it into the environment for a run.
- Tokens created with a key are permanent: every probe deletes what it creates in a `finally`, then `list_webhooks` confirms.
- Guard any `send_email` action to a token's own inbox with a `condition` on `$request.type$`, or it loops.
- Never point an outbound action or schedule at a webhook.site URL; use `https://example.com/` as the harmless target. The platform disables recursive actions and emails the owner.
- Do not invite or delete real users, and do not send email to real addresses.
