"""Exercise every MCP tool against the real webhook.site API through the real server.

Starts ``server.py`` as a subprocess, talks to it over stdio with the official MCP
client (so schemas, serialization and the lifespan run exactly as a client sees
them), calls every tool with real side effects, and deletes everything it made.

Usage:
    WEBHOOK_SITE_API_KEY=... python scripts/live_tool_check.py [--record DIR]

--record DIR writes DIR/http.jsonl (every HTTP exchange the server made, tagged
with the tool call that caused it) and DIR/tools.json (every tool call with its
arguments and result), sanitised. tests/test_replay_recordings.py replays them.

Exit code 1 if any tool call did not behave as expected.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://webhook.site"
EXPECTED_TOOLS = 31


class Check:
    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self.results: list[tuple[str, bool, str]] = []
        self.calls: list[dict[str, Any]] = []
        self._started = 0

    async def call(self, tool: str, expect_success: bool | None = True, **args: Any) -> dict[str, Any]:
        """Call a tool and record PASS/FAIL. expect_success=None records without judging."""
        label = f"{tool}({args.get('action', '')})".replace("()", "")
        # Sequence numbers are assigned when the call starts, like the server's
        # recorder does, so overlapping calls line up between both recordings.
        self._started += 1
        seq = self._started
        try:
            raw = await self.session.call_tool(tool, args, read_timeout_seconds=150)
            payload = self._payload(raw)
            self.calls.append({"seq": seq, "tool": tool, "args": args, "result": payload})
        except Exception as exc:  # transport / schema errors are failures too
            self.results.append((label, False, f"exception: {exc}"))
            print(f"FAIL {label}: exception {exc}")
            return {"success": False, "message": str(exc)}
        ok = bool(payload.get("success"))
        judged = True if expect_success is None else ok == expect_success
        summary = payload.get("message", "")[:110 if judged else 400].replace("\n", " ")
        self.results.append((label, judged, summary))
        print(f"{'PASS' if judged else 'FAIL'} {label}: {summary}")
        return payload

    @staticmethod
    def _payload(raw: Any) -> dict[str, Any]:
        structured = getattr(raw, "structured_content", None)
        if isinstance(structured, dict) and "success" in structured:
            return structured
        for item in getattr(raw, "content", []) or []:
            text = getattr(item, "text", None)
            if text:
                try:
                    return json.loads(text)
                except ValueError:
                    return {"success": not raw.is_error, "message": text}
        return {"success": not getattr(raw, "is_error", False), "message": "<empty>"}

    def expect(self, condition: bool, label: str, detail: str = "") -> None:
        self.results.append((label, condition, detail))
        print(f"{'PASS' if condition else 'FAIL'} {label}: {detail}")


async def run(api_key: str, record_dir: Path | None = None) -> int:
    env = {**os.environ, "WEBHOOK_SITE_API_KEY": api_key}
    if record_dir is not None:
        record_dir.mkdir(parents=True, exist_ok=True)
        env["WEBHOOK_MCP_RECORD"] = str(record_dir / "http.jsonl")
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env, cwd=str(ROOT))
    created_tokens: list[str] = []
    cleanup: list[tuple[str, dict[str, Any]]] = []

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        c = Check(session)
        tools = await session.list_tools()
        names = sorted(t.name for t in tools.tools)
        c.expect(len(names) == EXPECTED_TOOLS, "list_tools", f"{len(names)} tools")

        try:
            status = await c.call("server_status")
            c.expect(status.get("account", {}).get("authenticated") is True and status.get("realtime_socket") == "connected", "server_status sees key, account and socket", json.dumps(status.get("account")))
            version = init.server_info.version
            c.expect(bool(version) and version == status.get("version"), "initialize names the version of the server", repr(version))

            # --- webhooks -----------------------------------------------------
            a = await c.call("create_webhook")
            token_a = a["token"]
            created_tokens.append(token_a)
            c.expect(a.get("premium") is True and a.get("expires_at") is None, "create_webhook is permanent+premium", str(a.get("expires_at")))

            alias = f"mcp-check-{token_a[:8]}"
            b = await c.call("configure_webhook", alias=alias, default_status=201, default_content='{"ok":true}', default_content_type="application/json", cors=True)
            token_b = b.get("token") or (await c.call("create_webhook"))["token"]
            created_tokens.append(token_b)
            c.expect(b.get("alias") == alias and b["url"].endswith(alias), "configure_webhook create applied alias", b.get("url", ""))
            by_alias = await c.call("get_webhook_info", webhook_token=alias)
            c.expect(by_alias.get("token") == token_b, "webhook_token accepts an alias (resolved through GET /token/{alias})", str(by_alias.get("token")))
            by_email = await c.call("get_webhook_info", webhook_token=f"{token_b}@emailhook.site")
            c.expect(by_email.get("token") == token_b, "webhook_token accepts the inbox address", str(by_email.get("token")))

            upd = await c.call("configure_webhook", webhook_token=token_b, default_status=203, request_limit=100, timeout=1, description="live tool check")
            info_b = await c.call("get_webhook_info", webhook_token=token_b)
            c.expect(info_b.get("default_status") == 203 and info_b.get("dns", "").endswith(".dnshook.site"), "configure_webhook update + get_webhook_info", f"status={info_b.get('default_status')} limit={info_b.get('request_limit')}")
            c.expect(info_b.get("description") == "live tool check", "configure_webhook description (undocumented field) persists", str(info_b.get("description")))
            captured = httpx.get(f"{SITE}/{token_b}", timeout=30)
            c.expect(captured.status_code == 203, "UUID URL answers with the updated status at once", f"{captured.status_code}")
            via_alias = httpx.get(f"{SITE}/{alias}", timeout=30)
            c.expect(via_alias.status_code in (201, 203) and "alias_cache_note" in upd, "alias URL may lag a settings change (~2 min platform cache, reported as alias_cache_note)", f"alias url={via_alias.status_code}")
            forced = httpx.post(f"{SITE}/{token_b}/503", content="retry me", timeout=30)
            c.expect(forced.status_code == 503, "capture URL with a status suffix answers that status (force_status_url)", str(forced.status_code))
            cleared = await c.call("configure_webhook", webhook_token=token_b, alias="")
            c.expect(cleared.get("alias") is None and cleared.get("default_status") == 203, "configure_webhook alias='' removes the alias and keeps other settings", f"alias={cleared.get('alias')} status={cleared.get('default_status')}")

            email = await c.call("get_webhook_email", webhook_token=token_a, validate=True)
            c.expect(email.get("email") == f"{token_a}@emailhook.site", "get_webhook_email", email.get("email", ""))

            listed = await c.call("list_webhooks", per_page=100, max_items=500)
            ids = {hook["token"] for hook in listed.get("webhooks", [])}
            c.expect({token_a, token_b} <= ids, "list_webhooks contains both new tokens", f"{len(ids)} tokens listed")

            # --- groups --------------------------------------------------------
            group = await c.call("manage_groups", action="create", name=f"mcp-check-{token_a[:6]}")
            group_id = group.get("group", {}).get("id")
            if group_id:
                cleanup.append(("manage_groups", {"action": "delete", "group_id": group_id}))
                await c.call("configure_webhook", webhook_token=token_b, group_id=group_id)
                await c.call("manage_groups", action="update", group_id=group_id, name=f"mcp-check-{token_a[:6]}-renamed")
                groups = await c.call("manage_groups", action="list")
                c.expect(any(g.get("id") == group_id for g in groups.get("groups", [])), "manage_groups list shows the group", "")

            # --- requests -------------------------------------------------------
            empty = await c.call("get_request", webhook_token=token_a)
            c.expect(empty.get("request", "missing") is None, "get_request on a URL that got nothing yet", empty.get("message", ""))
            unknown = await c.call("get_request", expect_success=False, webhook_token=str(uuid.uuid4()))
            c.expect("not found" in unknown.get("message", ""), "get_request on a URL that does not exist is an error", unknown.get("message", ""))
            nowhere = await c.call("send_requests", expect_success=False, webhook_token=str(uuid.uuid4()), data={"event": "lost"})
            c.expect("Sent 0/1" in nowhere.get("message", "") and "not found" in nowhere["message"], "send_requests to a URL that does not exist is an error", nowhere.get("message", ""))
            await c.call("send_requests", webhook_token=token_a, data={"event": "one", "link": "https://example.com/verify?token=abc&u=1"}, headers={"X-Check": "1"})
            multi = await c.call("send_requests", webhook_token=token_a, payloads=[{"n": 1}, {"n": 2}], method="PUT", delay_ms=100)
            c.expect(multi.get("success_count") == 2, "send_requests PUT x2", str(multi.get("results", ""))[:80])
            upload = httpx.post(f"{SITE}/{token_a}", files={"report": ("report.txt", b"hello attachment", "text/plain")}, timeout=30)
            c.expect(upload.status_code == 200, "multipart upload captured", str(upload.status_code))
            await asyncio.sleep(2)

            page = await c.call("get_webhook_requests", webhook_token=token_a, limit=2, page=1)
            c.expect(len(page.get("requests", [])) == 2 and page.get("pagination", {}).get("is_last_page") is False, "get_webhook_requests page 1 of many", json.dumps(page.get("pagination")))
            page2 = await c.call("get_webhook_requests", webhook_token=token_a, limit=2, page=2)
            c.expect(len(page2.get("requests", [])) >= 1, "get_webhook_requests page 2", f"{len(page2.get('requests', []))} items")
            order = [r["sorting"] for r in page["requests"] + page2["requests"]]
            c.expect(bool(page["requests"][0].get("attachments")) and order == sorted(order, reverse=True), "get_webhook_requests lists the newest first (the upload)", str(order))

            found = await c.call("search_requests", webhook_token=token_a, query="method:PUT", limit=10)
            c.expect(found.get("total_found") == 2 and all(r["method"] == "PUT" for r in found["requests"]), "search_requests method:PUT", f"{found.get('total_found')} found")

            latest = await c.call("get_request", webhook_token=token_a)
            with_file = [r for r in page["requests"] + page2["requests"] if r.get("attachments")]
            c.expect(bool(with_file), "attachments surfaced on list results", str(with_file[0]["attachments"] if with_file else "none"))
            file_req = with_file[0] if with_file else latest["request"]
            by_id = await c.call("get_request", webhook_token=token_a, request_id=file_req["uuid"], raw=True)
            c.expect("raw_body" in by_id, "get_request by id with raw body", by_id.get("raw_content_type", ""))

            if with_file:
                att = with_file[0]["attachments"][0]
                dl = await c.call("download_request_file", webhook_token=token_a, request_id=file_req["uuid"], file_id=att["file_id"])
                import base64
                c.expect(base64.b64decode(dl.get("content_base64", "")) == b"hello attachment", "download_request_file content matches", f"{dl.get('size')} bytes {dl.get('content_type')}")

            links = await c.call("extract_links_from_request", webhook_token=token_a, request_id=None)
            noted = await c.call("update_request", webhook_token=token_a, request_id=file_req["uuid"], note="checked by live_tool_check")
            for _ in range(5):  # webhook.site shows a new note after about a second
                await asyncio.sleep(1)
                shown = (await c.call("get_request", webhook_token=token_a, request_id=file_req["uuid"])).get("request") or {}
                if shown.get("note"):
                    break
            c.expect(shown.get("note") == "checked by live_tool_check", "get_request shows the note of update_request", noted.get("note_path", ""))
            no_request = await c.call("update_request", expect_success=False, webhook_token=token_a, request_id=str(uuid.uuid4()), note="lost")
            c.expect('(Request "' in no_request.get("message", ""), "a note on an unknown request says which one", no_request.get("message", "")[-90:])

            # dynamic response: token listens 5s, we answer the pending request (no socket listener attached)
            await c.call("configure_webhook", webhook_token=token_a, listen=5)

            async def slow_post() -> httpx.Response:
                async with httpx.AsyncClient(timeout=30) as http:
                    return await http.post(f"{SITE}/{token_a}", json={"dynamic": True})

            async def answer_held(sending: Any) -> tuple[dict[str, Any], Any]:
                """Answer a request that the URL holds, and return what its sender got."""
                pending = asyncio.create_task(sending)
                for _ in range(10):  # until the held request is there: sending it takes a while on a busy machine
                    await asyncio.sleep(0.5)
                    newest = (await c.call("get_request", webhook_token=token_a))["request"]["uuid"]
                    if newest not in seen:
                        break
                seen.add(newest)
                reply = await c.call("update_request", webhook_token=token_a, request_id=newest, response_content="answered dynamically", response_status=299)
                return reply, await pending

            seen = {latest["request"]["uuid"]}
            answered, response = await answer_held(slow_post())
            c.expect(answered.get("response_delivered") is True and response.status_code == 299 and response.text == "answered dynamically", "update_request answered the held request", f"api_status={answered.get('response_api_status')}; caller got {response.status_code} {response.text[:30]!r}")
            answered, sent = await answer_held(c.call("send_requests", webhook_token=token_a, data={"dynamic": "tool"}))
            c.expect(answered.get("response_delivered") is True and [entry.get("status_code") for entry in sent.get("results", [])] == [299], "send_requests counts a request as sent that was answered through Set Response", sent.get("message", ""))
            too_late = await c.call("update_request", webhook_token=token_a, request_id=answered["request_id"], response_content="too late")
            c.expect(too_late.get("response_delivered") is False, "update_request says when nobody is waiting any more", f"api_status={too_late.get('response_api_status')}")
            await c.call("configure_webhook", webhook_token=token_a, listen=0)

            # --- custom actions + email flow ----------------------------------
            types = await c.call("manage_custom_actions", action="types")
            c.expect(len(types.get("types", [])) >= 63, "manage_custom_actions types catalogue", f"{len(types.get('types', []))} types")
            one = await c.call("manage_custom_actions", action="types", type="send_email")
            c.expect(one.get("params", {}).get("recipient", {}).get("required") is True, "manage_custom_actions types detail", str(one.get("verified", {}).get("status")))
            variables = await c.call("manage_custom_actions", action="variables")
            c.expect("request.method" in variables.get("live_base_variable_names", []), "variables reference includes the live GET /variables names", str(len(variables.get("live_base_variable_names", []))))
            queue = await c.call("manage_queues", action="create", name=f"mcp-check-{token_a[:6]}", amount=10, duration=60, expiry=3600)
            queue_id = queue.get("queue", {}).get("id")
            if queue_id:
                cleanup.append(("manage_queues", {"action": "delete", "queue_id": queue_id}))
                await c.call("manage_queues", action="update", queue_id=queue_id, amount=5)
                queues = await c.call("manage_queues", action="list")
                mine = next((q for q in queues.get("queues", []) if q.get("id") == queue_id), {})
                c.expect(mine.get("amount") == 5 and mine.get("duration") == 60, "manage_queues update merged the profile", str({k: mine.get(k) for k in ("amount", "duration", "expiry")}))
                queued = await c.call("manage_custom_actions", webhook_token=token_a, action="create", type="log", order=9, parameters={"text": "queued"}, queue=True, queue_id=queue_id)
                c.expect(queued.get("action", {}).get("queue_id") == queue_id, "custom action attached to a queue profile", str(queued.get("action", {}).get("queue_id")))
            rejected = await c.call("manage_custom_actions", expect_success=False, webhook_token=token_a, action="create", type="http", parameters={})
            c.expect("url" in rejected.get("message", ""), "manage_custom_actions validates required params before calling the API", rejected.get("message", "")[:80])
            # Disabled, so that no request meets the second one if webhook.site saves it without parameters.
            misspelt, newer = [
                await c.call("manage_custom_actions", expect_success=expected, webhook_token=token_a, action="create", type=type_, order=9, parameters={}, disabled=True)
                for type_, expected in (("send_mail", False), ("google_sheets_find_row", None))
            ]
            c.expect("Did you mean: send_email" in misspelt.get("message", ""), "an action type webhook.site refuses is answered with a similar one", misspelt.get("message", ""))
            said = [answer.get("message", "").split(" The reference has no")[0] for answer in (misspelt, newer)]
            c.expect(said[0] != said[1], "webhook.site knows an action type that is newer than the reference", newer.get("message", ""))
            if newer.get("action"):
                await c.call("manage_custom_actions", webhook_token=token_a, action="delete", action_id=newer["action"]["uuid"])
            guard = await c.call("manage_custom_actions", webhook_token=token_a, action="create", type="condition", order=1, parameters={"input": "$request.type$", "operator": "neq", "value": "web", "action": "stop"})
            log_action = await c.call("manage_custom_actions", webhook_token=token_a, action="create", type="log", order=2, parameters={"text": "seen $request.method$"}, name="live check log")
            c.expect(log_action.get("action", {}).get("name") == "live check log", "manage_custom_actions create stores the name", str(log_action.get("action", {}).get("name")))
            log_id = log_action.get("action", {}).get("uuid")
            actions = await c.call("manage_custom_actions", webhook_token=token_a, action="list")
            # guard + log + the queued log action attached to the queue profile above
            c.expect(len(actions.get("actions", [])) == 3, "manage_custom_actions list", f"{len(actions.get('actions', []))} actions")
            tested = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="script", parameters={"script": "echo('live check')"}, request_id=file_req["uuid"])
            c.expect("live check" in json.dumps(tested.get("result", {})), "manage_custom_actions test ran the script", "")
            await c.call("manage_custom_actions", webhook_token=token_a, action="update", action_id=log_id, parameters={"text": "updated $request.method$"})
            after_update = await c.call("manage_custom_actions", webhook_token=token_a, action="list")
            renamed = next((a for a in after_update.get("actions", []) if a.get("uuid") == log_id), {})
            c.expect(renamed.get("name") == "live check log", "manage_custom_actions update keeps the name (a bare PUT drops it)", str(renamed.get("name")))
            kept = await c.call("manage_custom_actions", webhook_token=token_a, action="create", type="set_variable", order=4, parameters={"name": "kept", "value": "before"})
            kept_id = kept.get("action", {}).get("uuid")
            await c.call("manage_custom_actions", webhook_token=token_a, action="update", action_id=kept_id, parameters={"value": "after"})
            chain = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="log", order=8, parameters={"text": "kept is $kept$"}, request_id=file_req["uuid"])
            c.expect("kept is after" in json.dumps(chain.get("result", {})), "updating one parameter keeps the others, and test runs the saved actions too", json.dumps(chain.get("result", {}).get("output", {}))[-90:])
            await c.call("manage_custom_actions", webhook_token=token_a, action="delete", action_id=kept_id)
            regex_cond = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="conditions", parameters={"conditions": [{"input": "abc123", "operator": "regex", "value": "/^[a-z]+\\d+$/"}], "mode": "all", "action": "noop"}, request_id=file_req["uuid"])
            c.expect("1 of 1 conditions matched" in json.dumps(regex_cond.get("result", {})), "conditions action accepts the regex operator", json.dumps(regex_cond.get("result", {}))[:80])
            empty_cond = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="condition", parameters={"input": "", "operator": "eq", "value": "", "action": "noop"}, request_id=file_req["uuid"])
            c.expect("evaluated to YES" in json.dumps(empty_cond.get("result", {})), "condition compares with an empty text", json.dumps(empty_cond.get("result", {}))[:120])
            math_var = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="set_variable", parameters={"name": "m", "value": "round(1 + 2.5, 0)", "mode": "math"}, request_id=file_req["uuid"])
            c.expect('set to \\"4\\"' in json.dumps(math_var.get("result", {})), "set_variable math mode evaluates the expression", json.dumps(math_var.get("result", {}))[:80])
            script_ref = await c.call("manage_custom_actions", action="script_reference", search="json")
            c.expect(script_ref.get("count", 0) >= 5 and all(f.get("exists_live") for f in script_ref.get("functions", [])), "manage_custom_actions script_reference (names verified live)", f"{script_ref.get('count')} functions")
            executed = await c.call("manage_custom_actions", webhook_token=token_a, action="execute", request_id=file_req["uuid"])
            c.expect("updated" in json.dumps(executed.get("result", {})), "manage_custom_actions execute used the updated action", "")

            mail_action = await c.call(
                "manage_custom_actions", webhook_token=token_a, action="create", type="send_email", order=3,
                parameters={"recipient": f"{token_a}@emailhook.site", "subject": "Verify your account", "is_html": True,
                            "content": '<p>Your verification code is 847291.</p><p><a href="https://example.com/verify?token=abc&amp;u=1">Verify your email</a></p>'},
            )

            async def trigger() -> None:
                await asyncio.sleep(6)  # after the first look at the list, which could find it too
                await c.call("send_requests", expect_success=None, webhook_token=token_a, data={"trigger": "mail"})

            task = asyncio.create_task(trigger())
            mail = await c.call("wait_for_email", webhook_token=token_a, timeout_seconds=90)
            await task
            email_data = mail.get("email") or {}
            c.expect(email_data.get("verification_codes") == ["847291"] and mail.get("source") == "socket", "wait_for_email got the code over the socket", f"source={mail.get('source')} codes={email_data.get('verification_codes')}")
            opened = await c.call("follow_email_link", expect_success=None, webhook_token=token_a, request_id=email_data.get("uuid"))
            c.expect(opened.get("opened_url") == "https://example.com/verify?token=abc&u=1" and opened.get("title") == "Example Domain", "follow_email_link opened the decoded link", f"{opened.get('status_code')} {opened.get('title')}")
            await c.call("manage_custom_actions", webhook_token=token_a, action="delete", action_id=mail_action.get("action", {}).get("uuid"))

            # --- respond_to_next_request (dynamic response, the whcli forward mechanism) ---
            async def call_and_capture() -> httpx.Response:
                await asyncio.sleep(1.5)
                async with httpx.AsyncClient(timeout=40) as http:
                    return await http.post(f"{SITE}/{token_a}", json={"needs": "an answer"})

            caller = asyncio.create_task(call_and_capture())
            answered = await c.call("respond_to_next_request", webhook_token=token_a, status=299, content='{"mocked": true}', headers={"X-Mock": "yes"}, timeout_seconds=30)
            response = await caller
            c.expect(answered.get("answered") is True and answered.get("request", {}).get("content", "").startswith('{"needs"'), "respond_to_next_request captured the held request", f"set_response_status={answered.get('set_response_status')} via {answered.get('listened_via')}")
            c.expect(response.status_code == 299 and response.text == '{"mocked": true}' and response.headers.get("x-mock") == "yes", "the waiting caller received the dynamic response", f"{response.status_code} {response.text[:30]!r}")
            listen_after = await c.call("get_webhook_info", webhook_token=token_a)
            c.expect(listen_after.get("listen") == 0, "listen restored after respond_to_next_request", f"listen={listen_after.get('listen')}")
            with_listen = await c.call("configure_webhook", listen=4, default_status=204)
            if with_listen.get("token"):
                created_tokens.append(with_listen["token"])
                c.expect(with_listen.get("listen") == 4, "configure_webhook create honours listen (POST ignores it, PUT follow-up)", f"listen={with_listen.get('listen')}")

            # --- wait_for_request over the socket --------------------------------
            async def fire() -> None:
                await asyncio.sleep(6)
                await c.call("send_requests", expect_success=None, webhook_token=token_a, data={"ping": time.time()})

            task = asyncio.create_task(fire())
            waited = await c.call("wait_for_request", webhook_token=token_a, timeout_seconds=30, request_type="web")
            await task
            c.expect(waited.get("source") == "socket", "wait_for_request delivered over the socket", f"source={waited.get('source')}")

            # --- DNSHook ---------------------------------------------------------------
            async def lookup() -> None:
                await asyncio.sleep(1)
                loop = asyncio.get_running_loop()
                try:
                    await loop.getaddrinfo(f"probe.{token_a}.dnshook.site", 80)
                except OSError:
                    pass  # the lookup itself is what webhook.site records

            task = asyncio.create_task(lookup())
            dns_hit = await c.call("wait_for_request", webhook_token=token_a, timeout_seconds=30, request_type="dns")
            await task
            # Resolvers may ask for NS before A; any record type proves the hook fired.
            c.expect(dns_hit.get("request", {}).get("type") == "dns" and bool(dns_hit["request"].get("method")), "wait_for_request captured a DNSHook lookup", f"source={dns_hit.get('source')} record={dns_hit.get('request', {}).get('method')}")
            dns_found = await c.call("search_requests", webhook_token=token_a, request_type="dns")
            c.expect(dns_found.get("total_found", 0) >= 1, "search_requests request_type=dns", f"{dns_found.get('total_found')} found")
            web_puts = await c.call("search_requests", webhook_token=token_a, request_type="web", query="method:PUT")
            dns_puts = await c.call("search_requests", webhook_token=token_a, request_type="dns", query="method:PUT")
            c.expect(web_puts.get("total_found") == 2 and dns_puts.get("total_found") == 0, "search_requests needs request_type and query to match", f"web={web_puts.get('total_found')} dns={dns_puts.get('total_found')}")

            # --- token settings that change behaviour ----------------------------------
            cloned = await c.call("configure_webhook", clone_from=token_b)
            if cloned.get("token"):
                created_tokens.append(cloned["token"])
                c.expect(cloned.get("default_status") == 203, "configure_webhook clone_from copies settings", f"status={cloned.get('default_status')}")
            quiet = await c.call("configure_webhook", request_limit=0)
            if quiet.get("token"):
                created_tokens.append(quiet["token"])
                await c.call("send_requests", webhook_token=quiet["token"], data={"stored": False})
                await asyncio.sleep(2)
                stored = await c.call("get_webhook_requests", webhook_token=quiet["token"])
                c.expect(stored.get("total_requests") == 0, "request_limit=0 stores nothing", f"{stored.get('total_requests')} stored")
                await c.call("manage_custom_actions", webhook_token=quiet["token"], action="create", type="rate_limit", order=1, parameters={"period": 60, "count": 1})
                limited = await c.call("send_requests", expect_success=False, webhook_token=quiet["token"], payloads=[{"n": 1}, {"n": 2}])
                c.expect("Sent 1/2" in limited.get("message", "") and "rate limited" in limited["message"], "send_requests says when a rate_limit action blocked a request", limited.get("message", ""))
            await c.call("configure_webhook", webhook_token=token_a, actions=False)
            await c.call("send_requests", webhook_token=token_a, data={"actions": "off"})
            await asyncio.sleep(2)
            silent = await c.call("get_request", webhook_token=token_a)
            with_actions = await c.call("get_request", webhook_token=token_a, request_id=waited["request"]["uuid"])
            on, off = (answer["request"].get("custom_action_output") for answer in (with_actions, silent))
            c.expect(bool(on) and not off, "actions=false skips custom actions", f"on={str(on)[:60]} off={off}")
            await c.call("configure_webhook", webhook_token=token_a, actions=True)
            # On token_b, because a queued action such as the one of token_a replaces what the others printed.
            broken = await c.call("manage_custom_actions", webhook_token=token_b, action="create", type="script", order=1, parameters={"script": "echo('before')\nx = 5 + \"4\""})
            broken_id = broken.get("action", {}).get("uuid")
            await c.call("send_requests", webhook_token=token_b, data={"script": "fails"})
            await asyncio.sleep(2)
            failed = (await c.call("get_request", webhook_token=token_b)).get("request") or {}
            printed = failed.get("custom_action_output", {}).get(broken_id, "")
            c.expect(failed.get("custom_action_errors") == [broken_id] and printed.startswith("before\nCannot use operator"), "get_request shows what a custom action printed and why it failed", repr(printed))

            # webhook.site stores a condition it will not look at, and the action behind it then runs every time.
            async def printed_by(action_id: str) -> str | None:
                await c.call("send_requests", webhook_token=token_b, data={"for": "the condition"})
                await asyncio.sleep(2)
                answer = await c.call("get_request", webhook_token=token_b)
                return ((answer.get("request") or {}).get("custom_action_output") or {}).get(action_id)

            fails = {"conditions": [{"input": "a", "operator": "eq", "value": "b"}], "mode": "all", "action": "noop"}
            gate = await c.call("manage_custom_actions", webhook_token=token_b, action="create", type="conditions", order=2, parameters=fails)
            gate_id = gate.get("action", {}).get("uuid", "")
            gated = await c.call("manage_custom_actions", webhook_token=token_b, action="create", type="log", order=3, parameters={"text": "ran"}, condition=gate_id.upper())
            gated_id = gated.get("action", {}).get("uuid", "")
            refusals = [
                (await c.call("manage_custom_actions", expect_success=False, webhook_token=token_b, action="create", type="log", order=order, parameters={"text": "x"}, condition=condition)).get("message", "")
                for order, condition in ((2, gate_id), (4, broken_id), (4, str(uuid.uuid4())))
            ]
            unusable = [
                (await c.call("manage_custom_actions", expect_success=False, webhook_token=token_b, action="test", type=type_, parameters=parameters)).get("message", "")
                for type_, parameters in (
                    ("condition", {"input": "$request.method$", "operator": "ex", "value": "x", "action": "stop"}),
                    ("conditions", {**fails, "mode": "any"}),
                    ("http", {"url": "https://example.com/", "headers": {"X-A": "1"}}),
                )
            ]
            c.expect("not 'ex'" in unusable[0] and "not 'any'" in unusable[1] and "headers as text" in unusable[2], "parameters webhook.site saves but cannot use are refused", " | ".join(unusable)[:200])
            wanted = ("needs a lower order", "is a script action", "is no action of this webhook")
            c.expect(all(why in message for why, message in zip(wanted, refusals, strict=True)), "a condition webhook.site would ignore is refused", " | ".join(refusals)[:200])
            held = await printed_by(gated_id)
            disabled = await c.call("manage_custom_actions", webhook_token=token_b, action="update", action_id=gate_id, disabled=True)
            unheld = await printed_by(gated_id)
            removed = await c.call("manage_custom_actions", webhook_token=token_b, action="delete", action_id=gate_id)
            left = await printed_by(gated_id)
            c.expect(held == "Skipped action due to condition" and unheld == left == "ran", "an action runs every time once its condition is disabled or deleted", f"{held!r}, {unheld!r}, {left!r}")
            told = [answer.get("ignored_conditions", {}).get(gated_id, "") for answer in (gated, disabled, removed)]
            c.expect(not told[0] and "is disabled" in told[1] and "is no action" in told[2], "the update and the delete say so", str(told))
            in_place = await c.call("manage_custom_actions", webhook_token=token_b, action="test", type="log", parameters={"text": "in its place"}, action_id=gated_id)
            output = in_place.get("result", {}).get("output", {})
            c.expect(output.get(gated_id) == ["in its place"], "test runs the given action in place of the saved one", str(output)[:120])
            misplaced = await c.call("manage_custom_actions", expect_success=False, webhook_token=token_b, action="test", type="log", parameters={"text": "x"}, action_id=gate_id)
            c.expect("No custom action" in misplaced.get("message", ""), "test in place of an unknown action is refused", misplaced.get("message", ""))

            # The tools refuse a row without `value`. Saved past them, it makes the URL answer every request with a 500.
            # That is not tried here: the people who run webhook.site have to look into such errors.
            row = {"input": "$request.query.x$", "operator": "ex"}
            no_value = await c.call("manage_custom_actions", expect_success=False, webhook_token=token_b, action="create", type="conditions", order=9, parameters={"conditions": [row], "mode": "all", "action": "noop"})
            c.expect("in every row" in no_value.get("message", ""), "an action that would break the URL is refused", no_value.get("message", ""))
            aged = await c.call("delete_all_requests", webhook_token=token_a, date_to="now-7d")
            c.expect(aged.get("success") is True, "delete_all_requests with a date expression", aged.get("message", "")[:60])

            # --- security ------------------------------------------------------------
            ssrf = await c.call("generate_oob_payloads", webhook_token=token_a, kind="ssrf", identifier="lc-ssrf")
            xss = await c.call("generate_oob_payloads", webhook_token=token_a, kind="xss", identifier="lc-xss")
            canary = await c.call("generate_oob_payloads", webhook_token=token_a, kind="canary", canary_type="dns")
            c.expect(bool(ssrf.get("callback_payloads")) and xss.get("success") and canary.get("success"), "generate_oob_payloads ssrf/xss/canary", "")
            https_url = ssrf.get("callback_payloads", {}).get("https_url")
            if https_url:
                httpx.get(https_url, timeout=30)
                await asyncio.sleep(2)
            hits = await c.call("check_for_callbacks", webhook_token=token_a, since_minutes=5, identifier="lc-ssrf")
            c.expect(hits.get("detected") is True and hits.get("total_callbacks") == 1, "check_for_callbacks saw exactly the SSRF hit", f"detected={hits.get('detected')} total={hits.get('total_callbacks')}")

            # --- export ------------------------------------------------------------
            exported = await c.call("export_webhook_data", webhook_token=token_a, limit=200)
            c.expect(exported.get("request_count", 0) >= 6 and any(r.get("html_content") for r in exported.get("requests", [])), "export_webhook_data json includes html", f"{exported.get('request_count')} rows")
            printed = [r["custom_action_output"] for r in exported.get("requests", []) if r.get("custom_action_output")]
            c.expect(bool(printed), "export_webhook_data json includes custom action output", f"{len(printed)} requests, {str(printed[:1])[:80]}")
            c.expect("checked by live_tool_check" in [r.get("note") for r in exported.get("requests", [])], "export_webhook_data json includes notes", "")
            csv = await c.call("export_webhook_data", webhook_token=token_a, format="csv")
            c.expect(csv.get("csv", "").startswith("uuid,") and csv.get("request_count") == exported.get("request_count"), "export_webhook_data csv counts the same requests", f"{csv.get('request_count')} rows, {csv.get('csv', '').count(chr(10))} lines")
            failed_ids = [r.get("custom_action_errors") for r in exported.get("requests", [])]
            c.expect("format=json" in csv.get("custom_action_errors_note", "") and not any(failed_ids), "export_webhook_data csv says that Array is no error", f"json: {failed_ids}"[:120])
            few = await c.call("export_webhook_data", webhook_token=token_a, format="csv", limit=2)
            c.expect(few.get("request_count") == 2 and few.get("truncated") is True and few.get("total") == exported.get("request_count"), "export_webhook_data csv says when the limit left requests out", f"{few.get('request_count')} of {few.get('total')}")
            # The export endpoint allows 3 calls a minute; the 4th must fail with a clear wait, not hang.
            limited = None
            for _ in range(3):
                limited = await c.call("export_webhook_data", expect_success=None, webhook_token=token_a, format="csv")
                if limited.get("success") is False:
                    break
            c.expect(limited is not None and limited.get("success") is False and "Rate limited: retry after" in limited.get("message", ""), "export rate limit surfaces Retry-After", limited.get("message", "")[:100] if limited else "")

            # --- global variables, templates, schedules, databases, users -------------
            var = await c.call("manage_global_variables", action="create", name="mcp_live_check", value="1")
            var_id = var.get("variable", {}).get("id")
            if var_id:
                cleanup.append(("manage_global_variables", {"action": "delete", "variable_id": var_id}))
                await c.call("manage_global_variables", action="update", variable_id=var_id, value="2")
                vars_ = await c.call("manage_global_variables", action="list", search="mcp_live_check")
                c.expect(any(v.get("id") == var_id and v.get("value") == "2" for v in vars_.get("variables", [])), "manage_global_variables list reflects update", "")

            bad_tpl = await c.call("manage_templates", expect_success=False, action="create", name=f"mcp-check-{token_a[:6]}", actions=[{"type": "conditions", "order": 1, "parameters": {"conditions": [row], "mode": "all", "action": "noop"}}])
            c.expect("in every row" in bad_tpl.get("message", ""), "manage_templates refuses actions with unusable parameters", bad_tpl.get("message", ""))
            tpl = await c.call("manage_templates", action="create", name=f"mcp-check-{token_a[:6]}", actions=[{"type": "log", "order": 1, "parameters": {"text": "tpl"}}, {"type": "stop", "order": 2, "parameters": {}}], variables=[{"name": "example", "value": "1"}])
            tpl_id = tpl.get("template", {}).get("id")
            if tpl_id:
                cleanup.append(("manage_templates", {"action": "delete", "template_id": tpl_id}))
                await c.call("manage_templates", action="update", template_id=tpl_id, name=f"mcp-check-{token_a[:6]}-2")
                tpls = await c.call("manage_templates", action="list")
                mine = next((t for t in tpls.get("templates", []) if t.get("id") == tpl_id), {})
                listed = mine.get("actions") or []
                c.expect(mine.get("name", "").endswith("-2") and len(listed) == 2, "manage_templates update kept name and actions", f"name={mine.get('name')} actions={len(listed)}")
                same = await c.call("manage_templates", action="update", template_id=tpl_id, actions=listed)
                c.expect(len(same.get("template", {}).get("actions") or []) == 2, "manage_templates takes the actions as its list returns them", str([step.get("parameters") for step in listed]))

            sched = await c.call("manage_schedules", action="create", name=f"mcp-check-{token_a[:6]}", interval="daily", request_url="https://example.com/", request_method="GET", timeout=10, require_cert_expiry=30)
            c.expect(sched.get("schedule", {}).get("require_cert_expiry") == 30, "manage_schedules require_cert_expiry (undocumented field) persists", str(sched.get("schedule", {}).get("require_cert_expiry")))
            sched_id = sched.get("schedule", {}).get("id")
            if sched_id:
                cleanup.append(("manage_schedules", {"action": "delete", "schedule_id": sched_id}))
                await c.call("manage_schedules", action="get", schedule_id=sched_id)
                await c.call("manage_schedules", action="update", schedule_id=sched_id, name=f"mcp-check-{token_a[:6]}-2")
                await c.call("manage_schedules", action="run", schedule_id=sched_id)
                await asyncio.sleep(3)
                logs = await c.call("manage_schedules", action="logs", schedule_id=sched_id)
                c.expect(len(logs.get("logs", [])) >= 1, "manage_schedules logs after run", f"{len(logs.get('logs', []))} entries")
                scheds = await c.call("manage_schedules", action="list")
                c.expect(any(s.get("id") == sched_id for s in scheds.get("schedules", [])), "manage_schedules list", "")

            dbs = await c.call("manage_databases", action="list")
            db = await c.call("manage_databases", action="create", name=f"mcp-check-{token_a[:6]}", plan="db-s")
            db_id = db.get("database", {}).get("id")
            if db_id:
                cleanup.append(("manage_databases", {"action": "delete", "database_id": str(db_id)}))
                q = await c.call("manage_databases", action="query", database_id=str(db_id), query="select 1 as one")
                c.expect(q.get("result") == [{"one": 1}], "manage_databases query", str(q.get("result")))
                bound = await c.call("manage_databases", action="query", database_id=str(db_id), query="select ?::text as word", params=["bound"])
                c.expect(bound.get("result") == [{"word": "bound"}], "manage_databases query binds params", str(bound.get("result")))
                await c.call("manage_databases", action="update", database_id=str(db_id), name=f"mcp-check-{token_a[:6]}-2")
                whdb = await c.call("manage_custom_actions", webhook_token=token_a, action="test", type="database", parameters={"type": "whdb", "db_id": db_id, "statement": "select 1 as one", "params": [], "variable_name": "db"}, request_id=file_req["uuid"])
                whdb_out = " ".join(whdb.get("result", {}).get("output", {}).get("00000000-0000-4000-0000-000000000000", []))
                whdb_vars = whdb.get("result", {}).get("variables", {})
                c.expect("Statement executed" in whdb_out and whdb_vars.get("db.0.one") == 1, "database action type=whdb queries a Webhook.site Database", f"{whdb_out[:60]} db.0.one={whdb_vars.get('db.0.one')}")

            users = await c.call("manage_users", action="list")
            me = (users.get("users") or [{}])[0]
            if me.get("id"):
                await c.call("manage_users", action="update", user_id=me["id"], name=me.get("name"))

            # --- URL references and the since cursor -------------------------------
            by_url = await c.call("get_webhook_info", webhook_token=f"{SITE}/{token_a}")
            c.expect(by_url.get("token") == token_a, "webhook_token accepts a pasted webhook.site URL", str(by_url.get("token")))
            shouted = await c.call("get_request", webhook_token=token_a.upper(), request_id=file_req["uuid"].upper())
            c.expect((shouted.get("request") or {}).get("uuid") == file_req["uuid"], "ids in upper case are the same ids", shouted.get("message", ""))
            unknown = await c.call("get_webhook_info", expect_success=False, webhook_token="no-such-alias-mcp")
            c.expect("No webhook with alias" in unknown.get("message", ""), "unknown alias is a clear validation error", unknown.get("message", "")[:70])
            page_now = await c.call("get_webhook_requests", webhook_token=token_a, limit=100)
            cursor = page_now.get("next_since")
            c.expect(isinstance(cursor, int), "get_webhook_requests returns next_since", str(cursor))
            httpx.post(f"{SITE}/{token_a}", content="after-cursor", timeout=30)
            await asyncio.sleep(2)
            newer = await c.call("get_webhook_requests", webhook_token=token_a, since=cursor)
            c.expect(len(newer.get("requests", [])) == 1 and newer.get("next_since", 0) > cursor, "since cursor returns only what arrived after it", f"{len(newer.get('requests', []))} newer, next_since={newer.get('next_since')}")
            searched = await c.call("search_requests", webhook_token=token_a, query="method:POST OR method:PUT", since=cursor)
            c.expect(len(searched.get("requests", [])) == 1, "search_requests combines a query with since", f"{len(searched.get('requests', []))} matches")

            # The list shows a burst out of order at first. The cursor must not skip what is still missing.
            async with httpx.AsyncClient(timeout=30) as sender:
                await asyncio.gather(*(sender.post(f"{SITE}/{token_a}", content=f"burst-{n}") for n in range(8)))
            burst = await c.call("get_webhook_requests", webhook_token=token_a, since=newer.get("next_since"))
            await asyncio.sleep(2)
            rest = await c.call("get_webhook_requests", webhook_token=token_a, since=burst.get("next_since"))
            seen = sorted(req["content"] for page in (burst, rest) for req in page.get("requests", []))
            c.expect(seen == [f"burst-{n}" for n in range(8)], "next_since skips nothing in a burst", f"{len(burst.get('requests', []))} + {len(rest.get('requests', []))} of 8")

            # --- deletes ------------------------------------------------------------
            unreadable = await c.call("delete_all_requests", expect_success=False, webhook_token=token_a, date_to="2020-01-01")
            c.expect("nothing was deleted" in unreadable.get("message", ""), "delete_all_requests refuses a filter webhook.site cannot read", unreadable.get("message", "")[:80])
            # Refused before the server counts it, so c.call would shift the numbering of the recordings.
            typo = await session.call_tool("delete_all_requests", {"webhook_token": token_a, "typ": "dns"})
            by_type = await c.call("delete_all_requests", webhook_token=token_a, request_type="dns")
            c.expect(typo.is_error is True and by_type.get("matched", 0) >= 1, "an unknown argument is refused and deletes nothing", f"{typo.content[0].text[:80]} matched={by_type.get('matched')}")
            no_id = [await c.call("delete_request", expect_success=False, webhook_token=token_a, request_id=wrong) for wrong in (" ", "#3")]
            await asyncio.sleep(2)
            dns_left = await c.call("search_requests", webhook_token=token_a, request_type="dns")
            web_left = await c.call("search_requests", webhook_token=token_a, request_type="web")
            c.expect(dns_left.get("total_found") == 0 and web_left.get("total_found", 0) > 2, "delete_all_requests by type leaves the other types", f"dns={dns_left.get('total_found')} web={web_left.get('total_found')}")
            refused = all("nothing was sent" in answer.get("message", "") for answer in no_id)
            c.expect(refused and web_left.get("total_found", 0) > 2, "a request_id that is not an id deletes nothing", no_id[1].get("message", "")[:80])
            await c.call("delete_request", webhook_token=token_a, request_id=file_req["uuid"])
            bulk = await c.call("delete_all_requests", webhook_token=token_a, query="method:PUT")
            await asyncio.sleep(1)
            after = await c.call("search_requests", webhook_token=token_a, query="method:PUT")
            c.expect(after.get("total_found") == 0, "delete_all_requests removed the PUTs", f"{after.get('total_found')} left")
            newest = await c.call("get_request", webhook_token=token_a)
            await c.call("delete_request", webhook_token=token_a, request_id=newest["request"]["uuid"])
            next_one = (await c.call("get_request", webhook_token=token_a, raw=True)).get("request") or {}
            still_there = await c.call("get_webhook_requests", webhook_token=token_a, limit=1)
            c.expect([next_one.get("uuid")] == [r["uuid"] for r in still_there.get("requests", [])] != [newest["request"]["uuid"]], "get_request finds the newest one left after a delete", str(next_one.get("created_at")))
            await c.call("delete_all_requests", webhook_token=token_a)
            emptied = await c.call("get_request", webhook_token=token_a)
            c.expect(emptied.get("request", "missing") is None, "get_request on a URL that was emptied", emptied.get("message", ""))

        finally:
            for tool, args in reversed(cleanup):
                await c.call(tool, expect_success=None, **args)
            for tok in created_tokens:
                await c.call("delete_webhook", webhook_token=tok)
            remaining = await c.call("list_webhooks", per_page=100, max_items=500)
            left = {hook["token"] for hook in remaining.get("webhooks", [])} & set(created_tokens)
            c.expect(not left, "cleanup: created tokens deleted", f"left={left}")

        if record_dir is not None:
            from utils.recorder import drop_other_objects, sanitize

            calls = sorted(c.calls, key=lambda item: item["seq"])
            http_log = record_dir / "http.jsonl"
            exchanges = [json.loads(line) for line in http_log.read_text(encoding="utf-8").splitlines()]
            drop_other_objects(exchanges, calls)
            http_log.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in exchanges), encoding="utf-8")
            # Team member names appear as plain arguments (manage_users update); scrub them too.
            names = {
                user.get("name")
                for call in calls
                if call["tool"] == "manage_users"
                for user in (call["result"].get("users") or [])
                if user.get("name")
            }
            text = json.dumps({"calls": sanitize(calls)}, indent=1, ensure_ascii=False)
            for name in names:
                text = text.replace(json.dumps(name, ensure_ascii=False)[1:-1], "Recorded User")
            (record_dir / "tools.json").write_text(text + "\n", encoding="utf-8")
            print(f"recorded {len(c.calls)} tool calls to {record_dir}")

        failures = [(label, detail) for label, ok, detail in c.results if not ok]
        print("\n" + "=" * 70)
        print(f"{len(c.results) - len(failures)}/{len(c.results)} checks passed")
        for label, detail in failures:
            print(f"  FAILED {label}: {detail}")
        return 1 if failures else 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    key = os.environ.get("WEBHOOK_SITE_API_KEY", "").strip()
    if not key:
        print("Set WEBHOOK_SITE_API_KEY first", file=sys.stderr)
        sys.exit(2)
    target = None
    if "--record" in sys.argv:
        target = Path(sys.argv[sys.argv.index("--record") + 1])
    sys.exit(asyncio.run(run(key, target)))
