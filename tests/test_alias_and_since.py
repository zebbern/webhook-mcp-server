"""Aliases (and pasted URLs / addresses) resolve to the token; `since` is a sorting cursor.

Live facts behind these tests (2026-09-03):
- GET /token/{alias} answers 200 with the token object although the docs say aliases are not
  accepted in API URLs; GET /token/{alias}/requests really does 404.
- query `sorting:>N` returned exactly the requests created after the one with sorting N.
And from 2026-12-23: `sorting:<=N` works too, the Date header is the clock `sorting` goes by, and
in 10 of 24 bursts the list showed a capture up to 0.66 s before one that was made earlier.
"""

from __future__ import annotations

import re
from email.utils import formatdate

import httpx
import pytest
import respx

from models.app_context import AppContext
from models.schemas import SearchFilters, with_bounds
from services.account_service import AccountService
from services.actions_service import ActionsService
from services.bugbounty_service import BugBountyService
from services.database_service import DatabaseService
from services.request_service import RequestService
from services.schedule_service import ScheduleService
from services.webhook_service import WebhookService
from utils.http_client import WEBHOOK_SITE_API, WebhookHttpClient
from utils.validation import extract_token_reference, looks_like_alias, looks_like_uuid

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
ALIAS = "my-alias_1"
OTHER_ID = "6daee8d0-8234-4761-9350-ba5df7b40bd5"
TOKEN_OBJECT = {"uuid": TOKEN, "alias": ALIAS, "premium": True, "default_status": 200, "request_limit": 100}


@pytest.mark.parametrize(
    "value,expected",
    [
        (TOKEN, TOKEN),
        (ALIAS, ALIAS),
        (f"  {ALIAS} ", ALIAS),
        (f"https://webhook.site/{TOKEN}", TOKEN),
        (f"https://webhook.site/{ALIAS}/api/v1/hook?x=1", ALIAS),
        (f"http://webhook.site:443/{TOKEN}#frag", TOKEN),
        (f"https://webhook.site/#!/view/{TOKEN}", TOKEN),
        (f"https://webhook.site/#!/view/{TOKEN}/{OTHER_ID}/1", TOKEN),
        (f"https://webhook.site/token/{TOKEN}", TOKEN),
        (f"https://webhook.site/token/{TOKEN}/request/{OTHER_ID}/raw", TOKEN),
        (f"https://webhook.site/{ALIAS}/{TOKEN}", ALIAS),
        ("https://webhook.site/token", "token"),
        (f"https://{TOKEN}.webhook.site/anything", TOKEN),
        (f"{TOKEN}@emailhook.site", TOKEN),
        (f"{ALIAS}@email.webhook.site", ALIAS),
        (f"Signup <{TOKEN}@emailhook.site>", TOKEN),
        (f"{TOKEN}.dnshook.site", TOKEN),
        (f"sub.{TOKEN}.dnshook.site", TOKEN),
        (f"https://exfil.{TOKEN}.dnshook.site", TOKEN),
        ("https://example.com/not-a-token", "https://example.com/not-a-token"),
        ("someone@example.com", "someone@example.com"),
    ],
)
def test_extract_token_reference(value: str, expected: str) -> None:
    assert extract_token_reference(value) == expected


def test_alias_and_uuid_detection() -> None:
    assert looks_like_uuid(TOKEN) and not looks_like_alias(TOKEN)
    assert looks_like_alias(ALIAS) and looks_like_alias("abc") and looks_like_alias("a" * 32)
    assert not looks_like_alias("ab") and not looks_like_alias("a" * 33) and not looks_like_alias("has space")


def _ctx(client: WebhookHttpClient) -> object:
    app = AppContext(
        client=client,
        webhooks=WebhookService(client),
        requests=RequestService(client),
        bounty=BugBountyService(client),
        account=AccountService(client),
        actions=ActionsService(client),
        schedules=ScheduleService(client),
        databases=DatabaseService(client),
    )
    return type("Ctx", (), {"request_context": type("RC", (), {"lifespan_context": app})()})()


async def _run(tool: str, args: dict) -> dict:
    import server

    registered = server.mcp._tool_manager.get_tool(tool)  # type: ignore[attr-defined]
    async with WebhookHttpClient(api_key="k") as client:
        return await registered.run(args, context=_ctx(client))


@pytest.mark.asyncio
@respx.mock
async def test_alias_is_resolved_with_one_get_then_the_uuid_is_used() -> None:
    by_alias = respx.get(f"{WEBHOOK_SITE_API}/token/{ALIAS}").mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    by_uuid = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    result = await _run("get_webhook_info", {"webhook_token": ALIAS})
    assert result["success"] is True and result["token"] == TOKEN
    assert by_alias.call_count == 1 and by_uuid.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_pasted_url_and_email_forms_work_and_a_uuid_costs_no_lookup() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    listing = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(return_value=httpx.Response(200, json={"data": []}))
    for value in (f"https://webhook.site/{TOKEN}", f"{TOKEN}@emailhook.site", TOKEN):
        result = await _run("get_webhook_requests", {"webhook_token": value})
        assert result["success"] is True, result
    assert listing.call_count == 3
    assert not any(str(call.request.url).endswith(f"/token/{TOKEN}") for call in listing.calls)


@pytest.mark.asyncio
@respx.mock
async def test_a_token_in_upper_case_is_used_in_lower_case() -> None:
    """Live (2026-12-23): nothing below /token/{ID} is found, and the socket stays silent on such a channel."""
    listing = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(return_value=httpx.Response(200, json={"data": []}))
    for value in (TOKEN.upper(), f"https://webhook.site/{TOKEN.upper()}", f"{TOKEN.upper()}@emailhook.site", f"{TOKEN}.dnshook.site".upper()):
        result = await _run("get_webhook_requests", {"webhook_token": value})
        assert result["success"] is True, result
        assert (await _run("get_webhook_email", {"webhook_token": value}))["email"] == f"{TOKEN}@emailhook.site"
    assert listing.call_count == 4


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "tool,args",
    [
        ("get_request", {"request_id": OTHER_ID.upper()}),
        ("update_request", {"request_id": OTHER_ID.upper(), "note": "x"}),
        ("download_request_file", {"request_id": "r1", "file_id": OTHER_ID.upper()}),
        ("download_request_file", {"request_id": OTHER_ID.upper(), "file_id": "f1"}),
        ("delete_request", {"request_id": OTHER_ID.upper()}),
        ("follow_email_link", {"request_id": OTHER_ID.upper()}),
        ("extract_links_from_request", {"request_id": OTHER_ID.upper()}),
        ("manage_custom_actions", {"action": "execute", "request_id": OTHER_ID.upper()}),
        ("manage_custom_actions", {"action": "test", "type": "log", "parameters": {"text": "x"}, "request_id": OTHER_ID.upper()}),
        ("manage_custom_actions", {"action": "test", "type": "log", "parameters": {"text": "x"}, "action_id": OTHER_ID.upper()}),
        ("manage_custom_actions", {"action": "create", "type": "log", "parameters": {"text": "x"}, "order": 1, "condition": OTHER_ID.upper()}),
        ("manage_custom_actions", {"action": "delete", "action_id": OTHER_ID.upper()}),
    ],
    ids=lambda value: value if isinstance(value, str) else " ".join(value),
)
async def test_other_ids_in_upper_case_are_sent_in_lower_case(tool: str, args: dict) -> None:
    """Live: a request, file or action is not found by such an id, and a condition is passed over without a word."""
    saved = {"uuid": OTHER_ID, "type": "conditions", "order": 0, "disabled": False, "queue": False, "delay": 0, "condition": None}
    respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/actions").mock(return_value=httpx.Response(200, json={"data": [saved]}))
    respx.route(url__startswith=WEBHOOK_SITE_API).mock(return_value=httpx.Response(200, json={}))  # only what is sent counts
    await _run(tool, {"webhook_token": TOKEN, **args})
    sent = " ".join(str(call.request.url) + call.request.content.decode() for call in respx.calls)
    assert OTHER_ID in sent and OTHER_ID.upper() not in sent


@pytest.mark.asyncio
@respx.mock
async def test_unknown_alias_and_garbage_are_validation_errors() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/token/nope-alias").mock(
        return_value=httpx.Response(404, json={"success": False, "error": {"message": "Token not found"}})
    )
    missing = await _run("get_webhook_info", {"webhook_token": "nope-alias"})
    assert missing["success"] is False and "No webhook with alias 'nope-alias'" in missing["message"]
    garbage = await _run("get_webhook_info", {"webhook_token": "https://example.com/x y"})
    assert garbage["success"] is False and "Invalid webhook token" in garbage["message"]


@pytest.mark.asyncio
@respx.mock
async def test_optional_token_tools_still_work_without_one() -> None:
    result = await _run("manage_custom_actions", {"action": "types", "type": "log"})
    assert result["success"] is True and result["type"] == "log"


@pytest.mark.asyncio
@respx.mock
async def test_update_on_an_aliased_token_reports_the_alias_cache() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/token/{ALIAS}").mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    respx.put(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json={**TOKEN_OBJECT, "default_status": 203}))
    result = await _run("configure_webhook", {"webhook_token": ALIAS, "default_status": 203})
    assert result["success"] is True and "2 minutes" in result["alias_cache_note"]
    respx.put(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json={**TOKEN_OBJECT, "alias": None}))
    plain = await _run("configure_webhook", {"webhook_token": TOKEN, "alias": ""})
    assert plain["success"] is True and "alias_cache_note" not in plain


# --- since cursor -----------------------------------------------------------


def test_with_bounds_wraps_an_existing_query() -> None:
    assert with_bounds(None, None) is None and with_bounds("method:PUT", None) == "method:PUT"
    assert with_bounds(None, 5) == "sorting:>5" and with_bounds(None, None, 7) == "sorting:<=7"
    assert with_bounds("method:POST OR method:PUT", 5) == "(method:POST OR method:PUT) AND sorting:>5"
    assert with_bounds("method:POST", 5, 7) == "(method:POST) AND sorting:>5 AND sorting:<=7"
    assert SearchFilters(request_type="email", query="content:x", since=9).to_params()["query"] == "(type:email AND (content:x)) AND sorting:>9"


@pytest.mark.asyncio
@respx.mock
async def test_get_all_passes_the_cursor_and_returns_the_next_one() -> None:
    route = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(
        return_value=httpx.Response(200, json={"data": [
            {"uuid": "a", "sorting": 1788472548588803, "method": "POST"},
            {"uuid": "b", "sorting": 1788472548944304, "method": "POST"},
        ], "is_last_page": True})
    )
    async with WebhookHttpClient() as client:
        result = await RequestService(client).get_all(TOKEN, 10, None, page=1, since=1788472548220448)
    assert route.calls[0].request.url.params["query"] == "sorting:>1788472548220448"
    assert route.calls[0].request.url.params["sorting"] == "oldest"
    assert result.data["next_since"] == 1788472548944304
    assert result.data["requests"][0]["sorting"] == 1788472548588803


def _fake_list(request: httpx.Request) -> httpx.Response:
    """The list endpoint as seen live: oldest first unless sorting=newest, `sorting:>N` as a cursor."""
    params = request.url.params
    events = [{"uuid": f"r{n}", "sorting": n, "type": "web", "method": "POST"} for n in range(1, 6)]
    after = int(params["query"].rsplit(">", 1)[1]) if ">" in params.get("query", "") else 0
    events = [event for event in events if event["sorting"] > after]
    if params.get("sorting") == "newest":
        events.reverse()
    size = int(params["per_page"])
    return httpx.Response(200, json={"data": events[:size], "total": len(events), "is_last_page": len(events) <= size})


@pytest.mark.asyncio
@respx.mock
async def test_the_first_page_is_the_newest_and_the_cursor_never_skips() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(side_effect=_fake_list)
    first = await _run("get_webhook_requests", {"webhook_token": TOKEN, "limit": 2})
    assert [req["uuid"] for req in first["requests"]] == ["r5", "r4"] and first["next_since"] == 5

    # Five events arrived after cursor 0, the one an empty inbox gives. Two fit on a page: walk them all.
    for tool, extra in (("get_webhook_requests", {}), ("search_requests", {}), ("search_requests", {"sorting": "newest"})):
        cursor, walked = 0, []
        for _ in range(3):
            page = await _run(tool, {"webhook_token": TOKEN, "limit": 2, "since": cursor, **extra})
            walked += [req["uuid"] for req in page["requests"]]
            cursor = page["next_since"]
        assert walked == ["r1", "r2", "r3", "r4", "r5"], tool


class _Busy:
    """The list as seen live: a capture shows up a while after it was made, and not always in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, captures: list[tuple[str, float, float]]) -> None:
        self.start = 1_788_000_000.0
        self.now = 0.4  # seconds after `start`
        self.captures = captures  # name, when it was made, when it is visible
        self.asked: list[float] = []
        self.fails: set[int] = set()  # which calls of the list fail
        monkeypatch.setattr("services.request_service.asyncio.sleep", self._sleep)
        respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(side_effect=self._list)

    async def _sleep(self, seconds: float) -> None:
        self.now += seconds

    def _list(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(self.now)
        if len(self.asked) in self.fails:
            return httpx.Response(502, text="Bad Gateway")
        params = request.url.params
        rows = [
            {"uuid": name, "sorting": int((self.start + made) * 1_000_000), "type": "web", "method": "POST"}
            for name, made, visible in self.captures
            if visible <= self.now
        ]
        for sign, value in re.findall(r"sorting:(>|<=)(\d+)", params.get("query", "")):
            rows = [row for row in rows if (row["sorting"] > int(value)) == (sign == ">")]
        rows.sort(key=lambda row: row["sorting"], reverse=params["sorting"] == "newest")
        size = int(params["per_page"])
        clock = {"date": formatdate(self.start + self.now, usegmt=True)}
        return httpx.Response(200, headers=clock, json={"data": rows[:size], "total": len(rows), "is_last_page": len(rows) <= size})


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("tool", ["get_webhook_requests", "search_requests"])
async def test_a_cursor_does_not_skip_what_a_newer_capture_overtook(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    captures = [("a", 0.0, 0.3), ("overtaken", 0.2, 1.7), ("b", 0.3, 0.9), ("c", 3.0, 4.4), ("d", 3.1, 3.5), ("e", 9.0, 10.5)]
    site = _Busy(monkeypatch, captures)
    walked, cursor = [], 0
    for pause in (0.6, 0.1, 0.5, 0.1, 5.0, 3.0):
        site.now += pause
        page = await _run(tool, {"webhook_token": TOKEN, "limit": 10, "since": cursor})
        walked += [req["uuid"] for req in page["requests"]]
        cursor = page["next_since"]
    assert walked == ["a", "overtaken", "b", "c", "d", "e"]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("tool", ["get_webhook_requests", "search_requests"])
async def test_a_failing_second_look_keeps_the_page_and_skips_nothing(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    site = _Busy(monkeypatch, [("a", -9.0, -8.0), ("overtaken", 0.2, 1.7), ("b", 0.3, 0.5)])
    site.now, site.fails = 0.6, {2}
    first = await _run(tool, {"webhook_token": TOKEN, "limit": 10, "since": 0})
    site.now += 5
    second = await _run(tool, {"webhook_token": TOKEN, "limit": 10, "since": first["next_since"]})
    assert first["success"] is True and [req["uuid"] for req in first["requests"]] == ["a", "b"]
    assert [req["uuid"] for req in second["requests"]] == ["overtaken", "b"]

    # The cursor never goes back behind the one it was called with.
    site.now, site.fails = 0.6, {len(site.asked) + 2}
    third = await _run(tool, {"webhook_token": TOKEN, "limit": 10, "since": second["next_since"] - 1})
    assert [req["uuid"] for req in third["requests"]] == ["b"] and third["next_since"] == second["next_since"] - 1


@pytest.mark.asyncio
@respx.mock
async def test_a_listing_right_after_a_burst_shows_all_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Busy(monkeypatch, [("a", 0.0, 0.3), ("b", 0.2, 1.7), ("c", 0.35, 1.5), ("later", 2.5, 2.8)])
    page = await _run("get_webhook_requests", {"webhook_token": TOKEN, "limit": 10})
    assert [req["uuid"] for req in page["requests"]] == ["c", "b", "a"] and page["pagination"]["total"] == 3
    assert len(site.asked) == 2 and site.asked[1] - site.asked[0] <= 3

    # The usual case costs nothing: what is there is old enough.
    site.now = 60.0
    page = await _run("get_webhook_requests", {"webhook_token": TOKEN, "limit": 10})
    assert [req["uuid"] for req in page["requests"]] == ["later", "c", "b", "a"] and len(site.asked) == 3


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("since,total,cursor", [(42, 0, 42), (None, 0, 0), (None, 5, None)])
async def test_the_cursor_of_an_empty_page(since: int | None, total: int, cursor: int | None) -> None:
    """Kept as it was; 0 for an empty inbox; unknown on a page after the last one, which still says the total."""
    empty = {"data": [], "total": total, "is_last_page": True}
    respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests").mock(return_value=httpx.Response(200, json=empty))
    async with WebhookHttpClient() as client:
        listed = await RequestService(client).get_all(TOKEN, 10, None, since=since)
        found = await RequestService(client).search(TOKEN, SearchFilters(query="method:POST", since=since))
    assert listed.data["next_since"] == cursor and found.data["next_since"] == cursor
