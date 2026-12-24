"""Arguments a tool does not have are refused, through the same protocol path a client uses.

The SDK ignores them, which turned delete_all_requests(request_type="email") into
"delete everything" while the tool had no such filter.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from mcp import Client

import server
from models.schemas import combine_query
from utils.http_client import WEBHOOK_SITE_API

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
REQUESTS = f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests"
BULK_DELETE = f"{WEBHOOK_SITE_API}/token/{TOKEN}/request"
# Answers copied from the live API (2026-12-22).
DELETED = httpx.Response(200, json={"status": True})
INVALID_QUERY = httpx.Response(400, json={"success": False, "error": {"message": "Invalid query", "id": ""}})


def _page(total: int) -> httpx.Response:
    return httpx.Response(200, json={"data": [], "total": total, "per_page": 1, "current_page": 1, "is_last_page": True})


async def _call(tool: str, arguments: dict) -> tuple[bool, str]:
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments)
    return bool(result.is_error), result.content[0].text


@pytest.mark.asyncio
async def test_every_tool_refuses_an_argument_it_does_not_have() -> None:
    async with Client(server.mcp) as client:
        tools = (await client.list_tools()).tools
        for tool in tools:
            result = await client.call_tool(tool.name, {"no_such_argument": 1})
            assert result.is_error, tool.name
            assert f"{tool.name} was not run: it has no argument 'no_such_argument'" in result.content[0].text
    assert len(tools) == 31


N8N_CHAT = {"sessionId": "s", "action": "sendMessage", "chatInput": "hi", "toolCallId": "c"}


@pytest.mark.asyncio
@respx.mock
async def test_a_misspelled_filter_does_not_delete_everything() -> None:
    """Not even in a call from n8n, whose extra names are ignored otherwise."""
    async with Client(server.mcp) as client:
        for name in ("request_typ", "requestType", "_query"):
            for added in ({}, N8N_CHAT):
                result = await client.call_tool("delete_all_requests", {"webhook_token": TOKEN, name: "email", **added})
                text = result.content[0].text
                assert result.is_error and f"it has no argument '{name}' (did you mean" in text and "sessionId" not in text
    assert not respx.calls


@pytest.mark.asyncio
@respx.mock
async def test_n8n_can_still_delete() -> None:
    respx.get(REQUESTS).mock(return_value=_page(2))
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    await _call("delete_all_requests", {"webhook_token": TOKEN, "request_type": "email", **N8N_CHAT})
    await _call("delete_all_requests", {"webhook_token": TOKEN, **N8N_CHAT})
    assert [dict(call.request.url.params) for call in bulk.calls] == [{"query": "type:email"}, {}]


@pytest.mark.asyncio
@respx.mock
async def test_what_is_not_an_id_sends_nothing() -> None:
    """Live: DELETE /token/{token}/request/ answers {"status": true} and deletes every request.

    httpx sends the same for "#3" and "?", and ".." or its encoded form names the URL itself.
    """
    async with Client(server.mcp) as client:
        for wrong in ("", " ", ".", "..", "#3", "?", "?id=3", "a/..", "%2e%2e", "a b", "\\"):
            for tool, arguments in (
                ("delete_request", {"request_id": wrong}),
                ("update_request", {"request_id": wrong, "note": "x"}),
                ("download_request_file", {"request_id": wrong, "file_id": "f"}),
                ("manage_custom_actions", {"action": "delete", "action_id": wrong}),
            ):
                result = await client.call_tool(tool, {"webhook_token": TOKEN, **arguments})
                assert "is not a valid id, nothing was sent" in result.content[0].text, (tool, wrong)
    assert not respx.calls


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "added",
    [
        pytest.param({"random_string": "x"}, id="cursor"),
        pytest.param({"wait_for_previous": True}, id="gemini-cli"),
        pytest.param({"_meta": {}, "__tool_use_purpose": "look"}, id="underscore"),
        pytest.param(N8N_CHAT, id="n8n-chat"),
        pytest.param({"headers": {}, "body": {"a": 1}, "executionMode": "production", "toolCallId": "c"}, id="n8n-webhook"),
    ],
)
async def test_client_added_arguments_do_not_fail_the_call(added: dict) -> None:
    respx.post(f"{WEBHOOK_SITE_API}/token").mock(return_value=httpx.Response(200, json={"uuid": TOKEN}))
    is_error, text = await _call("create_webhook", added)
    assert not is_error and json.loads(text)["token"] == TOKEN


@pytest.mark.asyncio
async def test_a_name_that_only_n8n_adds_is_a_mistake_from_anyone_else() -> None:
    is_error, text = await _call("configure_webhook", {"webhook_token": TOKEN, "action": False})
    assert is_error and "did you mean 'actions'?" in text


# --- the filters of delete_all_requests and export_webhook_data ---------------


@pytest.mark.asyncio
@respx.mock
async def test_delete_all_requests_by_type() -> None:
    listing = respx.get(REQUESTS).mock(return_value=_page(2))
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    is_error, text = await _call("delete_all_requests", {"webhook_token": TOKEN, "request_type": "email"})
    assert not is_error and json.loads(text)["matched"] == 2
    assert dict(bulk.calls[0].request.url.params) == {"query": "type:email"}
    assert listing.calls[0].request.url.params["query"] == "type:email"

    await _call("delete_all_requests", {"webhook_token": TOKEN, "request_type": "web", "query": "method:PUT OR method:GET"})
    assert bulk.calls[1].request.url.params["query"] == "type:web AND (method:PUT OR method:GET)"


@pytest.mark.asyncio
@respx.mock
async def test_delete_without_a_filter_still_clears_everything() -> None:
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    is_error, text = await _call("delete_all_requests", {"webhook_token": TOKEN})
    assert not is_error and json.loads(text)["filters_applied"] == "none (all requests)"
    assert not bulk.calls[0].request.url.query


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("name", ["query", "date_from", "date_to"])
async def test_a_blank_filter_is_refused_instead_of_deleting_everything(name: str) -> None:
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    _, text = await _call("delete_all_requests", {"webhook_token": TOKEN, name: " "})
    result = json.loads(text)
    assert result["success"] is False and f"{name} is blank" in result["message"]
    assert not bulk.called


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("name", ["query", "date_from", "date_to", "request_type"])
async def test_the_text_null_is_refused_instead_of_deleting_everything(name: str) -> None:
    """The SDK parses it as JSON, so the tool itself sees no filter."""
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    is_error, text = await _call("delete_all_requests", {"webhook_token": TOKEN, name: "null"})
    assert is_error and f"{name} is the text null" in text
    assert not bulk.called


def test_a_blank_query_leaves_only_the_type() -> None:
    # Live: "type:web AND ( )" is a 400 "Invalid query".
    assert combine_query("web", " ") == "type:web" and combine_query(None, " ") is None


@pytest.mark.asyncio
@respx.mock
async def test_a_filter_the_api_cannot_read_is_an_error_not_a_silent_success() -> None:
    """The bulk DELETE itself answers 200 {"status": true} for these and removes nothing."""
    respx.get(REQUESTS).mock(return_value=INVALID_QUERY)
    bulk = respx.delete(BULK_DELETE).mock(return_value=DELETED)
    _, text = await _call("delete_all_requests", {"webhook_token": TOKEN, "date_to": "2026-13-45"})
    result = json.loads(text)
    assert result["success"] is False and "nothing was deleted" in result["message"]
    assert not bulk.called


@pytest.mark.asyncio
@respx.mock
async def test_export_filters_by_type() -> None:
    listing = respx.get(REQUESTS).mock(return_value=_page(0))
    await _call("export_webhook_data", {"webhook_token": TOKEN, "request_type": "dns", "query": "method:A"})
    assert listing.calls[0].request.url.params["query"] == "type:dns AND (method:A)"
    export = respx.get(f"{REQUESTS}/export").mock(return_value=httpx.Response(200, text="uuid,type\n", headers={"content-type": "text/csv"}))
    await _call("export_webhook_data", {"webhook_token": TOKEN, "request_type": "dns", "format": "csv"})
    assert export.calls[0].request.url.params["query"] == "type:dns"
