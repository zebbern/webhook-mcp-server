"""Offline tests for the 3.0 account features: pagination, raw downloads, new services and tools."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from models.schemas import WebhookConfig
from services.account_service import AccountService
from services.actions_service import ActionsService
from services.bugbounty_service import BugBountyService
from services.database_service import DatabaseService
from services.request_service import RequestService, preview_body
from services.schedule_service import ScheduleService
from services.webhook_service import WebhookService
from utils.http_client import WEBHOOK_SITE_API, RawResponse, WebhookApiError, WebhookHttpClient
from utils.validation import ValidationError, resolve_default_expiry, validate_http_status_code

from tests.test_reliability import RATE_LIMITED

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
BASE = f"{WEBHOOK_SITE_API}/token/{TOKEN}"


def _page(items: list, page: int, last_page: int, **extra) -> dict:
    return {
        "data": items,
        "current_page": page,
        "last_page": last_page,
        "next_page_url": None if page >= last_page else f"{WEBHOOK_SITE_API}/x?page={page + 1}",
        "per_page": len(items),
        **extra,
    }


# --- http client ----------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_paginate_walks_pages_until_last_page() -> None:
    route = respx.get(f"{WEBHOOK_SITE_API}/groups")
    route.side_effect = [
        httpx.Response(200, json=_page([{"id": 1}], 1, 3, total=3)),
        httpx.Response(200, json=_page([{"id": 2}], 2, 3, total=3)),
        httpx.Response(200, json=_page([{"id": 3}], 3, 3, total=3)),
    ]
    async with WebhookHttpClient() as client:
        items, pagination = await client.paginate("/groups", delay=0)
    assert [item["id"] for item in items] == [1, 2, 3]
    assert pagination["pages_fetched"] == 3
    assert pagination["is_last_page"] is True
    assert pagination["truncated"] is False
    assert route.calls[1].request.url.params["page"] == "2"


@pytest.mark.asyncio
@respx.mock
async def test_paginate_stops_on_is_last_page_and_caps_items() -> None:
    respx.get(f"{BASE}/requests").mock(
        side_effect=[
            httpx.Response(200, json={"data": [{"uuid": "a"}, {"uuid": "b"}], "is_last_page": False, "total": 5}),
            httpx.Response(200, json={"data": [{"uuid": "c"}, {"uuid": "d"}], "is_last_page": False, "total": 5}),
            httpx.Response(200, json={"data": [{"uuid": "e"}], "is_last_page": True, "total": 5}),
        ]
    )
    async with WebhookHttpClient() as client:
        items, pagination = await client.paginate(f"/token/{TOKEN}/requests", max_items=3, delay=0)
    assert [item["uuid"] for item in items] == ["a", "b", "c"]
    assert pagination["truncated"] is True
    assert pagination["total"] == 5


@pytest.mark.asyncio
@respx.mock
async def test_get_raw_caps_body_and_reports_content_type() -> None:
    respx.get(f"{BASE}/requests/export").mock(
        return_value=httpx.Response(200, content=b"a,b\n" * 100, headers={"content-type": "text/csv"})
    )
    async with WebhookHttpClient() as client:
        body = await client.get_raw(f"/token/{TOKEN}/requests/export", accept="text/csv", max_bytes=40)
    assert len(body.content) == 40
    assert body.truncated is True
    assert body.content_type == "text/csv"


class _Blocks(httpx.AsyncByteStream):
    def __init__(self, *sizes: int) -> None:
        self.sizes = sizes

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for size in self.sizes:
            yield b"x" * size


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(("sizes", "cut"), [((40,), False), ((20, 20), False), ((40, 1), True), ((20, 20, 20), True), ((41,), True)])
async def test_a_body_cut_exactly_at_the_limit_is_called_truncated(sizes: tuple[int, ...], cut: bool) -> None:
    respx.get(f"{BASE}/request/r1/raw").mock(return_value=httpx.Response(200, stream=_Blocks(*sizes)))
    async with WebhookHttpClient() as client:
        body = await client.get_raw(f"/token/{TOKEN}/request/r1/raw", max_bytes=40)
    assert (len(body.content), body.truncated) == (40, cut)


@pytest.mark.asyncio
@respx.mock
async def test_delete_raises_on_http_error() -> None:
    respx.delete(f"{BASE}").mock(return_value=httpx.Response(404, text="gone"))
    async with WebhookHttpClient() as client:
        with pytest.raises(WebhookApiError) as info:
            await client.delete(f"/token/{TOKEN}")
    assert info.value.status_code == 404


# --- webhook service --------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_configure_creates_with_default_expiry_when_unset() -> None:
    route = respx.post(f"{WEBHOOK_SITE_API}/token").mock(
        return_value=httpx.Response(201, json={"uuid": TOKEN, "premium": True, "expires_at": None})
    )
    async with WebhookHttpClient() as client:
        service = WebhookService(client, default_expiry=600)
        created = await service.configure(WebhookConfig(default_status=201, request_limit=0))
        explicit = await service.configure(WebhookConfig(expiry=60))
        plain = await service.create()
    assert created.data["applied_settings"] == {"default_status": 201, "request_limit": 0, "expiry": 600}
    assert json.loads(route.calls[1].request.content)["expiry"] == 60
    assert json.loads(route.calls[2].request.content) == {"expiry": 600}
    assert plain.data["premium"] is True and plain.data["email"].endswith("@emailhook.site")


@pytest.mark.asyncio
@respx.mock
async def test_configure_updates_existing_token_without_resetting_the_rest() -> None:
    # Seen live 2026-09-03: PUT with only {"alias"} reset status/content/timeout/cors.
    respx.get(BASE).mock(
        return_value=httpx.Response(
            200,
            json={
                "uuid": TOKEN, "default_status": 203, "default_content": "keep-me", "default_content_type": "text/html",
                "timeout": 2, "listen": 0, "cors": True, "alias": None, "request_limit": 50, "actions": False,
                "group_id": None, "description": None, "expiry": None, "expires_at": None,
            },
        )
    )
    route = respx.put(BASE).mock(return_value=httpx.Response(200, json={"uuid": TOKEN, "alias": "my-hook"}))
    async with WebhookHttpClient() as client:
        result = await WebhookService(client).configure(
            WebhookConfig(alias="my-hook", listen=5, actions=False), webhook_token=TOKEN
        )
    assert json.loads(route.calls[0].request.content) == {
        "default_status": 203, "default_content": "keep-me", "default_content_type": "text/html",
        "timeout": 2, "listen": 5, "cors": True, "alias": "my-hook", "request_limit": 50, "actions": False,
    }
    assert result.data["url"] == f"{WEBHOOK_SITE_API}/my-hook"
    assert result.data["updated_settings"] == {"listen": 5, "alias": "my-hook", "actions": False}


@pytest.mark.asyncio
@respx.mock
async def test_get_info_includes_every_address() -> None:
    respx.get(BASE).mock(return_value=httpx.Response(200, json={"uuid": TOKEN, "alias": None}))
    async with WebhookHttpClient() as client:
        result = await WebhookService(client).get_info(TOKEN)
    assert result.data["dns"] == f"{TOKEN}.dnshook.site"
    assert result.data["subdomain_url"] == f"https://{TOKEN}.webhook.site"


def test_resolve_default_expiry() -> None:
    assert resolve_default_expiry(None) is None
    assert resolve_default_expiry(" ") is None
    assert resolve_default_expiry("0") is None
    assert resolve_default_expiry("3600") == 3600
    with pytest.raises(ValueError):
        resolve_default_expiry("later")
    with pytest.raises(ValueError):
        resolve_default_expiry("999999999")


def test_a_status_no_answer_can_have_is_refused() -> None:
    """Live: a URL set to 100, 102 or 199 stored each request, and the caller got a 502 or no answer."""
    for status in (200, 204, 599):
        validate_http_status_code(status)
    for status in (100, 102, 199, 600):
        with pytest.raises(ValidationError, match=f"must be 200-599, got {status}"):
            validate_http_status_code(status)


# --- request service --------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("request_id", [None, "", "r1"])
async def test_the_raw_body_is_of_the_request_shown(request_id: str | None, no_retry_pause: None) -> None:
    """Live: `latest` was already another one in the second call when requests kept coming in, and both calls can 404 at first."""
    first = respx.get(f"{BASE}/request/{request_id or 'latest'}").mock(
        side_effect=[
            *([] if request_id else [_not_found('Request "r1"')]),
            httpx.Response(200, json={"uuid": "r1", "type": "web", "method": "POST", "content": "{}"}),
        ]
    )
    raw = respx.get(f"{BASE}/request/r1/raw").mock(
        side_effect=[_not_found('Request "r1"'), httpx.Response(200, content=b'{"hello":1}', headers={"content-type": "application/json"})]
    )
    async with WebhookHttpClient() as client:
        result = await RequestService(client).get_request(TOKEN, request_id=request_id, raw=True)
    assert first.call_count == (1 if request_id else 2) and raw.call_count == 2
    assert result.data["request"]["uuid"] == "r1"
    assert result.data["raw_body"] == '{"hello":1}'


def _not_found(what: str) -> httpx.Response:
    """The 404 of the live API (2026-12-23)."""
    return httpx.Response(404, json={"success": False, "error": {"message": f"{what} not found", "id": ""}})


def _listed(*requests: dict) -> httpx.Response:
    total = len(requests)
    return httpx.Response(200, json={"data": requests, "total": total, "per_page": 1, "current_page": 1, "is_last_page": True, "from": 1, "to": total})


@pytest.fixture
def no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("services.request_service.LATEST_RETRY_SECONDS", 0)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("request_id", [None, ""])
@pytest.mark.parametrize("answer", ["Request", 'Request "e4c7b0f9-5c04-4c6b-a827-d443893ed21f"'], ids=["never used", "cleared"])
async def test_get_request_of_an_empty_url_is_no_error(answer: str, request_id: str | None, no_retry_pause: None) -> None:
    respx.get(f"{BASE}/request/latest").mock(return_value=_not_found(answer))
    respx.get(f"{BASE}/requests").mock(return_value=_listed())
    async with WebhookHttpClient() as client:
        result = await RequestService(client).get_request(TOKEN, request_id=request_id)
    assert result.to_dict() == {"success": True, "message": "No requests found for this webhook", "request": None}


@pytest.mark.asyncio
@respx.mock
async def test_get_request_of_an_unknown_url_is_an_error(no_retry_pause: None) -> None:
    """Expired and deleted ones answer the same. It used to be "No requests found", a success."""
    respx.get(url__startswith=BASE).mock(return_value=_not_found(f'Token "{TOKEN}"'))
    async with WebhookHttpClient() as client:
        with pytest.raises(WebhookApiError, match=f'Token "{TOKEN}" not found'):
            await RequestService(client).get_request(TOKEN)


@pytest.mark.asyncio
@respx.mock
async def test_get_request_finds_what_is_left_after_the_newest_was_deleted(no_retry_pause: None) -> None:
    """Live: `latest` goes on answering 404 with the id of the deleted one until the next request."""
    respx.get(f"{BASE}/request/latest").mock(return_value=_not_found('Request "1edeb904-35db-4fdd-884c-b4d8e5dd51ed"'))
    listing = respx.get(f"{BASE}/requests").mock(return_value=_listed({"uuid": "r1", "type": "web", "method": "POST", "content": "body 1"}))
    respx.get(f"{BASE}/request/r1/raw").mock(return_value=httpx.Response(200, content=b"body 1", headers={"content-type": "text/plain"}))
    async with WebhookHttpClient() as client:
        result = await RequestService(client).get_request(TOKEN, raw=True)
    assert result.data["request"]["uuid"] == "r1" and result.data["raw_body"] == "body 1"
    assert listing.calls[0].request.url.params["sorting"] == "newest"


LOG, SCRIPT, SILENT = "70ada624-9140-4f91-a345-b7beea3b0052", "b15132a8-6742-4ff1-b135-e3855074ce41", "5be00e06-2acb-4cf0-b322-1f19c0b689e1"


async def _shown_and_listed(**fields: object) -> tuple[dict, dict]:
    """One request as get_request returns it, and as the list does."""
    captured = {"uuid": "r1", "type": "web", "method": "POST", "content": "", **fields}
    respx.get(f"{BASE}/request/latest").mock(return_value=httpx.Response(200, json=captured))
    respx.get(f"{BASE}/requests").mock(return_value=_listed(captured))
    async with WebhookHttpClient() as client:
        service = RequestService(client)
        return (await service.get_request(TOKEN)).data["request"], (await service.get_all(TOKEN)).data["requests"][0]


@pytest.mark.asyncio
@respx.mock
async def test_get_request_shows_what_custom_actions_did() -> None:
    """Live: the lines each action printed, and the ids of the failed ones, whose last line is the reason."""
    reason = "Cannot use operator '+' with 'number' and 'string' @ line 2, position 5"
    shown, listed = await _shown_and_listed(
        custom_action_output={LOG: ["hello POST"], SCRIPT: ["before", reason], SILENT: []}, custom_action_errors=[SCRIPT]
    )
    assert shown["custom_action_output"] == {LOG: "hello POST", SCRIPT: f"before\n{reason}", SILENT: ""}
    assert shown["custom_action_errors"] == [SCRIPT]
    assert {key: value for key, value in shown.items() if not key.startswith("custom_action")} == listed


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("fields", [{"custom_action_output": [], "custom_action_errors": []}, {}], ids=["no action ran", "absent"])
async def test_get_request_is_silent_about_custom_actions_when_none_ran(fields: dict) -> None:
    shown, listed = await _shown_and_listed(**fields)
    assert shown == listed and "custom_action_output" not in shown


@pytest.mark.asyncio
@respx.mock
async def test_long_custom_action_output_is_shortened_but_keeps_the_reason() -> None:
    """Live: webhook.site keeps every line of a loop, and a line of up to 10,000 characters."""
    reason = "Cannot use operator '+' with 'number' and 'string' @ line 4, position 5"
    output = {SCRIPT: [*(f"line {n}" for n in range(1, 401)), reason], LOG: ["b" * 10_000 + "..."]}
    shown, _ = await _shown_and_listed(custom_action_output=output, custom_action_errors=[SCRIPT])
    script, log = shown["custom_action_output"][SCRIPT], shown["custom_action_output"][LOG]
    assert script.startswith("line 1\nline 2\n") and script.endswith(f"\nline 400\n{reason}")
    assert "truncated; use export_webhook_data" in script and "truncated; use export_webhook_data" in log
    assert len(script) < 2200 and len(log) < 2200


@pytest.mark.asyncio
@respx.mock
async def test_json_export_has_all_custom_action_output() -> None:
    results = {"custom_action_output": {SCRIPT: [f"line {n}" for n in range(1, 401)]}, "custom_action_errors": [SCRIPT]}
    respx.get(f"{BASE}/requests").mock(return_value=_listed({"uuid": "r1", **results}))
    async with WebhookHttpClient() as client:
        exported = (await RequestService(client).export_requests(TOKEN)).data["requests"][0]
    assert {key: exported.get(key) for key in results} == results


@pytest.mark.asyncio
@respx.mock
async def test_a_note_can_be_read_back() -> None:
    long = "n" * 5000  # update_request takes up to 10,000 characters
    shown, listed = await _shown_and_listed(note=long)
    assert shown["note"] == listed["note"] == preview_body(long)
    async with WebhookHttpClient() as client:
        exported = (await RequestService(client).export_requests(TOKEN)).data["requests"][0]
    assert exported["note"] == long
    shown, listed = await _shown_and_listed(note=None)
    assert "note" not in shown and "note" not in listed


@pytest.mark.asyncio
@respx.mock
async def test_a_note_on_an_unknown_request_says_which_one() -> None:
    """Live: the path from the docs only ever says that a token named "token" does not exist."""
    respx.put(f"{BASE}/request/r1").mock(return_value=_not_found('Request "r1"'))
    respx.put(f"{BASE}/requests/r1").mock(return_value=_not_found('Token "token"'))
    async with WebhookHttpClient() as client:
        result = await RequestService(client).update_request(TOKEN, "r1", note="hi")
    assert result.success is False and 'Request "r1" not found' in result.message


@pytest.mark.asyncio
@respx.mock
async def test_update_request_uses_singular_paths_with_documented_fallback() -> None:
    singular = respx.put(f"{BASE}/request/r1").mock(return_value=httpx.Response(404, json={}))
    plural = respx.put(f"{BASE}/requests/r1").mock(return_value=httpx.Response(200, json={"note": "hi"}))
    response = respx.put(f"{BASE}/request/r1/response").mock(return_value=httpx.Response(200, json={"status": 2}))
    async with WebhookHttpClient() as client:
        result = await RequestService(client).update_request(
            TOKEN, "r1", note="hi", response_content="ok", response_status=201, response_headers={"X": "1"}
        )
    assert singular.called and plural.called
    assert result.success is True
    assert result.data["note_path"].endswith("/requests/r1")
    assert result.data["response_api_status"] == 2 and result.data["response_delivered"] is True
    sent = json.loads(response.calls[0].request.content)
    assert base64.b64decode(sent["content"]) == b"ok"
    assert sent["status"] == 201 and sent["headers"] == {"X": "1"}


@pytest.mark.asyncio
@respx.mock
async def test_download_file_follows_redirect_and_base64_encodes() -> None:
    respx.get(f"{BASE}/request/r1/download/f1").mock(
        return_value=httpx.Response(302, headers={"location": "https://files.example/blob"})
    )
    respx.get("https://files.example/blob").mock(
        return_value=httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
    )
    async with WebhookHttpClient() as client:
        result = await RequestService(client).download_file(TOKEN, "r1", "f1")
    assert result.data["content_type"] == "image/png"
    assert base64.b64decode(result.data["content_base64"]) == b"\x89PNG"


@pytest.mark.asyncio
@respx.mock
async def test_export_json_pages_and_csv_uses_export_endpoint() -> None:
    respx.get(f"{BASE}/requests").mock(
        side_effect=[
            httpx.Response(200, json={"data": [{"uuid": "a", "html_content": "<b>x</b>"}], "is_last_page": False}),
            httpx.Response(200, json={"data": [{"uuid": "b"}], "is_last_page": True}),
        ]
    )
    respx.get(f"{BASE}/requests/export").mock(
        return_value=httpx.Response(200, content=b"uuid,type\na,web\nb,web\n", headers={"content-type": "text/csv"})
    )
    async with WebhookHttpClient() as client:
        service = RequestService(client)
        as_json = await service.export_requests(TOKEN, limit=200)
        as_csv = await service.export_requests(TOKEN, format="csv", query="type:web")
    assert [row["uuid"] for row in as_json.data["requests"]] == ["a", "b"]
    assert as_json.data["requests"][0]["html_content"] == "<b>x</b>"
    assert as_json.data["pagination"]["pages_fetched"] == 2
    assert as_csv.data["request_count"] == 2 and as_csv.data["csv"].startswith("uuid,type")


def _recorded_exports() -> tuple[bytes, list[str]]:
    """The CSV export of a live run, and the ids in the JSON export of the same URL."""
    calls = json.loads((Path(__file__).parent / "recordings" / "live" / "tools.json").read_text(encoding="utf-8"))["calls"]
    exports = {call["result"]["export_format"]: call["result"] for call in calls if call["tool"] == "export_webhook_data" and call["result"]["success"]}
    return exports["csv"]["csv"].encode(), [request["uuid"] for request in exports["json"]["requests"]]


@pytest.mark.asyncio
async def test_csv_export_counts_requests_and_not_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut off anywhere, only the requests that are there as a whole count."""
    exported, ids = _recorded_exports()
    starts = sorted(exported.index(f"\n{uuid},".encode()) + 1 for uuid in ids)
    ends = [*starts[1:], len(exported)]
    assert exported.count(b"\n") > len(ids) + 1, "no line breaks in the recorded bodies"

    client = WebhookHttpClient()
    service = RequestService(client)

    async def count(cut: int, truncated: bool) -> int:
        body = RawResponse(exported[:cut], "text/csv", 200, "", truncated=truncated)
        monkeypatch.setattr(client, "get_raw", AsyncMock(return_value=body))
        return (await service.export_requests(TOKEN, format="csv")).data["request_count"]

    assert await count(len(exported), truncated=False) == len(ids)
    for cut in sorted({*range(starts[0], len(exported), 40), *(end - back for end in ends for back in (0, 1, 2))}):
        assert await count(cut, truncated=True) == sum(end <= cut for end in ends), exported[cut - 40 : cut]


@pytest.mark.asyncio
@respx.mock
async def test_csv_export_with_large_and_binary_bodies() -> None:
    """Both seen live: the csv module stops at a field of 128 KB, and before Python 3.11 at a NUL."""
    rows = [b'r%d,"%s\n\0"\n' % (n, b"x" * 300_000) for n in range(20)]
    respx.get(f"{BASE}/requests/export").mock(
        side_effect=[
            httpx.Response(200, content=b"uuid,content\n" + b"".join(rows[:3]), headers={"content-type": "text/csv"}),
            httpx.Response(200, content=b"uuid,content\n" + b"".join(rows), headers={"content-type": "text/csv"}),
            httpx.Response(200, content=b"\n", headers={"content-type": "text/csv"}),  # an empty URL
        ]
    )
    async with WebhookHttpClient() as client:
        results = [await RequestService(client).export_requests(TOKEN, format="csv") for _ in range(3)]
    assert [(r.data["request_count"], r.data["truncated"]) for r in results] == [(3, False), (16, True), (0, False)]


@pytest.mark.asyncio
@respx.mock
async def test_csv_export_says_when_the_limit_leaves_requests_out() -> None:
    """Live: with limit=2 the file has two of three requests and does not say so."""
    file = httpx.Response(200, content=b"uuid,type\na,web\nb,web\n", headers={"content-type": "text/csv"})
    export = respx.get(f"{BASE}/requests/export").mock(return_value=file)
    page = {"data": [{"uuid": "a"}], "per_page": 1, "current_page": 1, "is_last_page": False}
    listing = respx.get(f"{BASE}/requests").mock(
        side_effect=[httpx.Response(200, json={**page, "total": 3}), httpx.Response(200, json={**page, "total": 2}), httpx.Response(**RATE_LIMITED)]
    )
    async with WebhookHttpClient() as client:
        service = RequestService(client)
        left_out, complete, unknown = [await service.export_requests(TOKEN, limit=2, format="csv", query="type:web") for _ in range(3)]
        fewer = await service.export_requests(TOKEN, limit=3, format="csv")
        export.mock(return_value=httpx.Response(200, content=b"uuid,type\n" + b"a,web\n" * 100, headers={"content-type": "text/csv"}))
        listing.mock(side_effect=[httpx.Response(200, json={**page, "total": 250})])
        capped = await service.export_requests(TOKEN, limit=500, format="csv")
    assert (left_out.data["truncated"], left_out.data["total"], left_out.message) == (True, 3, "Exported 2 requests as CSV (truncated)")
    assert (complete.data["truncated"], complete.data["total"], complete.message) == (False, 2, "Exported 2 requests as CSV")
    assert unknown.success and unknown.data["truncated"] is None and "Whether there are more is not known: " in unknown.message
    assert (capped.data["truncated"], capped.data["total"]) == (True, 250), "a page may hold only 100 rows, whatever the limit"
    assert listing.call_count == 4 and fewer.data["truncated"] is False, "below the limit nothing can be missing"
    asked, exported = listing.calls[0].request.url.params, export.calls[0].request.url.params
    assert dict(asked) == {**exported, "per_page": "1"} and exported["query"] == "type:web"


@pytest.mark.asyncio
@respx.mock
async def test_csv_export_says_that_array_is_no_error() -> None:
    """Live: custom_action_errors is the word Array for every request, whether an action failed or not."""
    exported, _ = _recorded_exports()
    plain = b"uuid,type,custom_action_errors,note\nr1,web,,\n"
    respx.get(f"{BASE}/requests/export").mock(side_effect=[httpx.Response(200, content=body) for body in (exported, plain)])
    async with WebhookHttpClient() as client:
        with_array, without = [(await RequestService(client).export_requests(TOKEN, format="csv")).data for _ in range(2)]
    assert b",Array," in exported and "format=json" in with_array["custom_action_errors_note"]
    assert "custom_action_errors_note" not in without


@pytest.mark.asyncio
@respx.mock
async def test_list_requests_exposes_pagination_and_attachments() -> None:
    respx.get(f"{BASE}/requests").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "uuid": "m1",
                        "type": "email",
                        "sender": "bounce@example.com",
                        "checks": {"spam": False, "dkim": True},
                        "email_truncated": True,
                        "files": {"attachment": {"id": "f1", "filename": "invoice.pdf", "size": 10, "content_type": "application/pdf"}},
                        "headers": {"from": ["a@b"], "subject": ["Hi"]},
                    }
                ],
                "is_last_page": True,
                "total": 1,
                "current_page": 2,
            },
        )
    )
    async with WebhookHttpClient() as client:
        service = RequestService(client)
        listed = await service.get_all(TOKEN, limit=5, page=2)
        email = service._format_email(listed.data["requests"][0] | {"headers": {"from": ["a@b"], "subject": ["Hi"]}, "sender": "bounce@example.com", "checks": {"spam": False}, "email_truncated": True, "files": {"attachment": {"id": "f1", "filename": "invoice.pdf"}}}, extract_links=True)
    assert listed.data["pagination"] == {
        "total": 1, "per_page": None, "current_page": 2, "last_page": None,
        "is_last_page": True, "pages_fetched": 1, "returned": 1, "truncated": False,
    }
    assert listed.data["requests"][0]["attachments"][0]["file_id"] == "f1"
    assert email["sender"] == "bounce@example.com" and email["email_truncated"] is True
    assert email["attachments"][0]["filename"] == "invoice.pdf"


def _captured(status: int) -> httpx.Response:
    """The answer of a URL that exists, whatever status it is set to (live, 2026-12-23)."""
    return httpx.Response(status, headers={"X-Request-Id": "6daee8d0-8234-4761-9350-ba5df7b40bd5", "X-Token-Id": TOKEN})


@pytest.mark.asyncio
@respx.mock
async def test_nothing_was_sent_to_a_url_that_does_not_exist() -> None:
    capture = respx.post(f"{WEBHOOK_SITE_API}/{TOKEN}")
    async with WebhookHttpClient() as client:
        service = RequestService(client)
        capture.side_effect = [_captured(404), _captured(500)]  # what the URL is set to answer
        assert (await service.send_multiple(TOKEN, [{}, {}])).success is True
        capture.side_effect = [_captured(200), _not_found(f'Token "{TOKEN}"')]  # it expired in between
        result = await service.send_multiple(TOKEN, [{}, {}])
        # What a rate_limit action answers (live, 2026-12-23). The request is not stored.
        limited = {"success": False, "error": {"message": "This URL is rate limited.", "id": ""}}
        capture.side_effect = [_captured(200), httpx.Response(429, json=limited)]
        blocked = await service.send_multiple(TOKEN, [{}, {}])
        # What a URL answers when one of its actions has parameters webhook.site cannot use (live, 2026-12-23).
        internal = {"success": False, "error": {"message": "Internal Error. Contact Webhook.site Support.", "id": "624f"}}
        capture.side_effect = [httpx.Response(500, json=internal)]
        broken = await service.send_multiple(TOKEN, [{}])
        # The same for a provider that does not exist.
        provider = {"success": False, "error": {"message": "Entity not found", "ids": ["11111111-1111-4111-8111-111111111111"]}}
        capture.side_effect = [httpx.Response(404, json=provider)]
        unknown = await service.send_multiple(TOKEN, [{}])
    assert broken.success is False and "500 (Internal Error" in broken.message and "unusable_actions" in broken.message
    for refused in (blocked, broken, unknown, result):
        assert "may have stored" not in refused.message and "may_have_arrived" not in refused.data["results"][-1]
    assert unknown.success is False and "404 (Entity not found)" in unknown.message and "provider_id that does not exist" in unknown.message
    assert "provider_id" not in result.message
    assert blocked.message.startswith("Sent 1/2") and "429 (This URL is rate limited.)" in blocked.message
    assert "unusable_actions" not in blocked.message
    assert result.success is False and result.message.startswith("Sent 1/2") and f'Token "{TOKEN}" not found' in result.message
    assert [entry["success"] for entry in result.data["results"]] == [True, False] and result.data["fail_count"] == 1


PROXY_PAGE = "<html><body><h1>502 Bad Gateway</h1>\nThe server returned an invalid or incomplete response.\n</body></html>\n"


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "outcome",
    [
        httpx.Response(502, html=PROXY_PAGE),  # the URL is set to answer 102 or 199, or a header has a blank in its name
        httpx.RemoteProtocolError("Server disconnected without sending a response."),  # 100 or 103
        httpx.RemoteProtocolError("peer closed connection without sending complete message body (received 1 bytes, expected 5)"),
        httpx.DecodingError("Error -3 while decompressing data: incorrect header check"),  # a Content-Encoding that is not true
        httpx.ReadTimeout(""),  # it takes longer than we wait
        httpx.ReadError(""),  # this one, 503 and 504 were not seen live, they are treated like the others
        httpx.Response(503, html=PROXY_PAGE),
        httpx.Response(504, html=PROXY_PAGE),
    ],
    ids=["502 page", "no answer", "half an answer", "unreadable", "too slow", "lost", "503", "504"],
)
async def test_a_request_without_a_usable_answer_may_have_arrived(outcome: httpx.Response | Exception) -> None:
    """Live: webhook.site had stored the request each time. "Sent 0/1" made people send it again."""
    respx.post(f"{WEBHOOK_SITE_API}/{TOKEN}").mock(side_effect=[_captured(200), outcome])
    async with WebhookHttpClient() as client:
        result = await RequestService(client).send_multiple(TOKEN, [{}, {}])
    assert result.success is False and "Sent 1/2" in result.message
    assert "may have stored the request all the same: look with get_webhook_requests before sending it again" in result.message
    assert [entry.get("may_have_arrived") for entry in result.data["results"]] == [None, True]
    assert "failed: ." not in result.message and ".." not in result.message
    assert "request failed: " in result.message if isinstance(outcome, Exception) else f"failed: {outcome.status_code} (<html>" in result.message


@pytest.mark.asyncio
@respx.mock
async def test_an_answer_given_through_set_response_does_not_name_the_request() -> None:
    """Live, 2026-12-24: the first four have no X-Request-Id, and the requests were stored. The others can be set as well."""
    answers = [httpx.Response(299, text="answered dynamically"), httpx.Response(200), httpx.Response(404, text="nothing here"), httpx.Response(422)]
    could_be_set = [
        httpx.Response(500, text="boom"),
        httpx.Response(400, json={"error": "no such order"}),
        httpx.Response(402, json={"error": {"message": "Your card was declined."}}),
        httpx.Response(500, json={"error": {"message": "Entity not found"}}),
        httpx.Response(422, json={"error": {"validation": {"amount": 5}}}),
        httpx.Response(404, content=b"gone", headers={"Content-Type": "text/plain; charset=utf-16"}),  # a charset that is not true
        httpx.Response(404, content=b"gone", headers={"Content-Type": "text/plain; charset=base64"}),
        httpx.Response(400, content=b"[" * 200_000),
    ]
    respx.post(f"{WEBHOOK_SITE_API}/{TOKEN}").mock(side_effect=[*answers, *could_be_set])
    async with WebhookHttpClient() as client:
        result = await RequestService(client).send_multiple(TOKEN, [{}] * 12)
    entries = result.data["results"]
    assert [entry.get("status_code") for entry in entries] == [299, 200] + [None] * 10
    assert [entry.get("may_have_arrived") for entry in entries] == [None, None] + [True] * 10
    assert "Sent 2/12" in result.message and "404 (nothing here). webhook.site may have stored the request all the same" in result.message
    assert "custom action" not in str(entries).lower()
    assert "422 (amount: 5)" in entries[8]["error"] and "404 (gone)" in entries[9]["error"] and "404 (gone)" in entries[10]["error"]


NGINX_PAGE = "<html>\r\n<head><title>{0}</title></head>\r\n<body>\r\n<center><h1>{0}</h1></center>\r\n<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n"
SITE_PAGE = (
    "<!-- Tip: Set the Accept header to application/json to get errors in JSON format. -->\n<!DOCTYPE html>\n<html>\n<head>\n"
    "    <title>Error: This URL is rate limited. - Webhook.site</title>\n"
)


@pytest.mark.asyncio
@respx.mock
async def test_what_webhook_site_or_its_proxy_refuses_has_not_arrived() -> None:
    """Live, 2026-12-23: nothing was stored. The last one is for a caller that does not ask for JSON."""
    refusals = [httpx.Response(405, html=NGINX_PAGE.format("405 Not Allowed")), httpx.Response(413, html=NGINX_PAGE.format("413 Request Entity Too Large"))]
    respx.post(f"{WEBHOOK_SITE_API}/{TOKEN}").mock(side_effect=[*refusals, httpx.Response(429, html=SITE_PAGE)])
    async with WebhookHttpClient() as client:
        result = await RequestService(client).send_multiple(TOKEN, [{}] * 3)
    assert "Sent 0/3" in result.message and "may_have_arrived" not in str(result.data) and "may have stored" not in str(result.data)


@pytest.mark.asyncio
@respx.mock
async def test_a_request_that_never_left_has_not_arrived() -> None:
    respx.post(f"{WEBHOOK_SITE_API}/{TOKEN}").mock(side_effect=httpx.ConnectError("All connection attempts failed"))
    async with WebhookHttpClient() as client:
        result = await RequestService(client).send_multiple(TOKEN, [{}])
    assert result.data["results"] == [{"index": 0, "success": False, "error": "POST request failed: All connection attempts failed"}]


@pytest.mark.asyncio
async def test_sending_waits_for_the_slowest_answer_a_url_can_be_set_to() -> None:
    """configure_webhook allows timeout=30 and listen=10. Live, timeout=30 alone ran into our own limit of 30 s."""
    async with WebhookHttpClient() as client:
        assert client._capture_client is not None and client._capture_client.timeout.read > 40
        assert client.client.timeout.read == 30


@pytest.mark.asyncio
@respx.mock
async def test_send_multiple_uses_method_and_headers() -> None:
    route = respx.put(f"{WEBHOOK_SITE_API}/{TOKEN}").mock(return_value=_captured(202))
    async with WebhookHttpClient() as client:
        result = await RequestService(client).send_multiple(
            TOKEN, payloads=[{"a": 1}, {"b": 2}], method="put", headers={"X-Test": "yes"}
        )
    assert result.data["success_count"] == 2
    assert route.calls[0].request.headers["X-Test"] == "yes"


# --- account, actions, schedules, databases ----------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_account_list_tokens_formats_and_paginates() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/token").mock(
        return_value=httpx.Response(200, json=_page([{"uuid": TOKEN, "alias": "hook", "premium": True}], 1, 1))
    )
    async with WebhookHttpClient(api_key="k") as client:
        result = await AccountService(client).list_tokens()
    hook = result.data["webhooks"][0]
    assert hook["url"] == f"{WEBHOOK_SITE_API}/hook" and hook["premium"] is True
    assert result.data["pagination"]["is_last_page"] is True


@pytest.mark.asyncio
@respx.mock
async def test_account_crud_paths() -> None:
    create = respx.post(f"{WEBHOOK_SITE_API}/global-variables").mock(return_value=httpx.Response(200, json={"id": 7}))
    respx.get(f"{WEBHOOK_SITE_API}/global-variables").mock(
        return_value=httpx.Response(200, json=_page([{"id": 7, "name": "v", "value": "1"}], 1, 1))
    )
    update = respx.put(f"{WEBHOOK_SITE_API}/global-variables/7").mock(return_value=httpx.Response(200, json={"id": 7, "value": "2"}))
    delete = respx.delete(f"{WEBHOOK_SITE_API}/global-variables/7").mock(return_value=httpx.Response(204))
    invite = respx.post(f"{WEBHOOK_SITE_API}/users/invite").mock(return_value=httpx.Response(200, json={"id": 9}))
    templates = respx.post(f"{WEBHOOK_SITE_API}/templates").mock(return_value=httpx.Response(200, json={"id": 3}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = AccountService(client)
        assert (await svc.create_variable("v", "1")).data["variable"]["id"] == 7
        assert (await svc.update_variable(7, value="2")).data["variable"]["value"] == "2"
        assert (await svc.delete_variable(7)).success is True
        assert (await svc.invite_user("Jo", "jo@example.com", 300)).data["user"]["id"] == 9
        assert (await svc.create_template("T", actions=[{"type": "log"}])).data["template"]["id"] == 3
    assert json.loads(create.calls[0].request.content) == {"name": "v", "value": "1"}
    # a value-only PUT would wipe the name on webhook.site, so the saved name is resent
    assert json.loads(update.calls[0].request.content) == {"name": "v", "value": "2"}
    assert delete.called
    assert json.loads(invite.calls[0].request.content)["user_type_id"] == 300
    assert json.loads(templates.calls[0].request.content)["actions"] == [{"type": "log"}]


@pytest.mark.asyncio
@respx.mock
async def test_actions_service_endpoints() -> None:
    listed = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [{"uuid": "a1"}]}))
    created = respx.post(f"{BASE}/actions").mock(return_value=httpx.Response(201, json={"uuid": "a2", "type": "log"}))
    tested = respx.post(f"{BASE}/test-action").mock(return_value=httpx.Response(200, json={"success": True, "result": {"output": {}}}))
    executed = respx.post(f"{BASE}/request/r1/execute").mock(return_value=httpx.Response(200, json={"success": True, "result": {}}))
    deleted = respx.delete(f"{BASE}/actions/a2").mock(return_value=httpx.Response(204))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        assert (await svc.list(TOKEN)).data["actions"] == [{"uuid": "a1"}]
        create = await svc.create(TOKEN, type="log", parameters={"text": "hi"}, order=1, queue=True, delay=5)
        test = await svc.test(TOKEN, type="script", parameters={"script": "echo('x')"}, request_id="r1")
        run = await svc.execute(TOKEN, "r1", error_notifications=True)
        gone = await svc.delete(TOKEN, "a2")
    assert listed.called and create.data["action"]["uuid"] == "a2"
    assert json.loads(created.calls[0].request.content) == {
        "type": "log", "order": 1, "parameters": {"text": "hi"}, "queue": True, "delay": 5,
    }
    assert tested.calls[0].request.url.params["request_id"] == "r1" and test.success is True
    assert executed.calls[0].request.url.params["error_notifications"] == "true" and run.success is True
    assert gone.success is True


@pytest.mark.asyncio
@respx.mock
async def test_schedule_service_endpoints() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/schedules").mock(return_value=httpx.Response(200, json=_page([{"id": 1}], 1, 1)))
    created = respx.post(f"{WEBHOOK_SITE_API}/schedules").mock(return_value=httpx.Response(200, json={"id": 2, "name": "ping"}))
    respx.post(f"{WEBHOOK_SITE_API}/schedules/2/run-now").mock(return_value=httpx.Response(200, json={"ok": True}))
    logs = respx.get(f"{WEBHOOK_SITE_API}/schedules/2/logs").mock(return_value=httpx.Response(200, json={"data": [{"id": 5}], "total": 1}))
    respx.delete(f"{WEBHOOK_SITE_API}/schedules/2").mock(return_value=httpx.Response(204))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ScheduleService(client)
        assert (await svc.list()).data["schedules"] == [{"id": 1}]
        made = await svc.create(name="ping", interval="5-minute", request_url="https://example.com", request_method="GET", ignored=None)
        assert (await svc.run_now(2)).data["status_code"] == 200
        assert (await svc.logs(2)).data["logs"] == [{"id": 5}]
        assert (await svc.delete(2)).success is True
    assert made.data["schedule"]["id"] == 2
    assert json.loads(created.calls[0].request.content) == {
        "name": "ping", "interval": "5-minute", "request_url": "https://example.com", "request_method": "GET",
    }
    assert logs.calls[0].request.headers["accept"] == "application/json"


@pytest.mark.asyncio
@respx.mock
async def test_database_service_query_reports_errors() -> None:
    respx.post(f"{WEBHOOK_SITE_API}/databases/9/query").mock(
        side_effect=[
            httpx.Response(200, json={"result": [{"id": 1}], "error": None, "time": 3}),
            httpx.Response(200, json={"result": None, "error": "relation missing", "time": 1}),
        ]
    )
    async with WebhookHttpClient(api_key="k") as client:
        svc = DatabaseService(client)
        ok = await svc.query("9", "select 1", params=[1])
        bad = await svc.query("9", "select * from nope")
    assert ok.success is True and ok.data["result"] == [{"id": 1}]
    assert bad.success is False and "relation missing" in bad.message


@pytest.mark.asyncio
@respx.mock
async def test_updates_merge_into_the_saved_record() -> None:
    respx.get(f"{BASE}/actions").mock(
        return_value=httpx.Response(200, json={"data": [{"uuid": "a1", "type": "log", "order": 3, "parameters": {"text": "old"}, "queue": True}]})
    )
    action_put = respx.put(f"{BASE}/actions/a1").mock(return_value=httpx.Response(201, json={"uuid": "a1"}))
    respx.get(f"{WEBHOOK_SITE_API}/schedules/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "name": "old", "interval": "daily", "request_url": "https://example.com", "request_method": "GET", "timeout": 10})
    )
    schedule_put = respx.put(f"{WEBHOOK_SITE_API}/schedules/5").mock(return_value=httpx.Response(200, json={"id": 5}))
    run = respx.post(f"{WEBHOOK_SITE_API}/schedules/5/run-now").mock(
        return_value=httpx.Response(302, headers={"location": f"{WEBHOOK_SITE_API}/control-panel/schedules/5/logs"})
    )
    respx.get(f"{WEBHOOK_SITE_API}/users").mock(
        return_value=httpx.Response(200, json=_page([{"id": 9, "name": "Jo", "email": "jo@example.com", "user_type_id": 100}], 1, 1))
    )
    user_put = respx.put(f"{WEBHOOK_SITE_API}/users/9").mock(return_value=httpx.Response(200, json={"id": 9}))
    respx.get(f"{WEBHOOK_SITE_API}/databases").mock(
        return_value=httpx.Response(200, json=_page([{"id": "77", "name": "db", "plan": "db-m", "group_id": None}], 1, 1))
    )
    db_put = respx.put(f"{WEBHOOK_SITE_API}/databases/77").mock(return_value=httpx.Response(200, json={"id": "77"}))
    async with WebhookHttpClient(api_key="k") as client:
        await ActionsService(client).update(TOKEN, "a1", parameters={"text": "new"})
        await ScheduleService(client).update(5, name="renamed")
        ran = await ScheduleService(client).run_now(5)
        await AccountService(client).update_user(9, name="Joanna")
        await DatabaseService(client).update("77", name="db2")
    assert json.loads(action_put.calls[0].request.content) == {"type": "log", "order": 3, "parameters": {"text": "new"}, "queue": True}
    assert json.loads(schedule_put.calls[0].request.content) == {
        "name": "renamed", "interval": "daily", "request_url": "https://example.com", "request_method": "GET", "timeout": 10,
    }
    assert run.called and ran.success is True and ran.data["logs_url"].endswith("/logs")
    assert json.loads(user_put.calls[0].request.content) == {"name": "Joanna", "email": "jo@example.com", "user_type_id": 100}
    assert json.loads(db_put.calls[0].request.content) == {"name": "db2", "plan": "db-m"}


# A saved http action as the API returned it live (2026-12-22).
HTTP_ACTION = {
    "uuid": "a1", "type": "http", "order": 1, "name": "n", "disabled": None, "queue": None, "delay": 0,
    "condition": None, "queue_id": None,
    "parameters": {"url": "https://example.com/", "method": "POST", "headers": "X-A: 1", "variable_name": "out"},
}


@pytest.mark.asyncio
@respx.mock
async def test_action_update_keeps_the_parameters_it_does_not_mention() -> None:
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [HTTP_ACTION]}))
    put = respx.put(f"{BASE}/actions/a1").mock(return_value=httpx.Response(201, json=HTTP_ACTION))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        await svc.update(TOKEN, "a1", parameters={"url": "https://example.com/new"})
        await svc.update(TOKEN, "a1", parameters={"headers": None})
        await svc.update(TOKEN, "a1", disabled=True)
    changed, cleared, untouched = (json.loads(call.request.content)["parameters"] for call in put.calls)
    assert changed == {**HTTP_ACTION["parameters"], "url": "https://example.com/new"}
    assert cleared == {"url": "https://example.com/", "method": "POST", "variable_name": "out"}
    assert untouched == HTTP_ACTION["parameters"]


@pytest.mark.asyncio
@respx.mock
async def test_action_type_change_starts_from_the_new_parameters() -> None:
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [HTTP_ACTION]}))
    put = respx.put(f"{BASE}/actions/a1").mock(return_value=httpx.Response(201, json=HTTP_ACTION))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match="'log' needs parameters: text"):
            await svc.update(TOKEN, "a1", type="log")
        assert not put.called
        await svc.update(TOKEN, "a1", type="log", parameters={"text": "x"})
    assert json.loads(put.calls[0].request.content)["parameters"] == {"text": "x"}


@pytest.mark.asyncio
@respx.mock
async def test_action_update_without_saved_parameters_or_without_the_action() -> None:
    # An action type without parameters comes back with [] instead of {}.
    respx.get(f"{BASE}/actions").mock(
        return_value=httpx.Response(200, json={"data": [{**HTTP_ACTION, "type": "dont_save", "parameters": []}]})
    )
    put = respx.put(f"{BASE}/actions/a1").mock(return_value=httpx.Response(201, json=HTTP_ACTION))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        await svc.update(TOKEN, "a1", name="renamed")
        with pytest.raises(ValidationError, match="No custom action 'gone'"):
            await svc.update(TOKEN, "gone", order=2)
    assert json.loads(put.calls[0].request.content)["name"] == "renamed"
    assert put.call_count == 1


GATE, OTHER_GATE, GATED = "6daee8d0-8234-4761-9350-ba5df7b40bd5", "387c19e0-20ac-469c-921c-d3f8ecd89a43", "c2be10d0-d88c-4411-b564-8b9797765564"
FIRST_GATE = "1b4e28ba-2fa1-41d2-883f-0016d3cca427"


def _action(uuid: str, order: int, type: str = "log", **fields: object) -> dict:
    """A saved action as the live API lists it."""
    return {
        "uuid": uuid, "token_id": TOKEN, "name": None, "type": type, "disabled": False, "queue": False, "queue_id": None,
        "delay": 0, "condition": None, "parameters": {"text": "x"}, "order": order, **fields,
    }


COMPARE = {"input": "a", "operator": "eq", "value": "b", "action": "noop"}


def _rows(*rows: dict, action: str = "noop") -> dict:
    return {"conditions": list(rows), "mode": "all", "action": action}


# Live, 2026-12-23: with each of these the action behind the condition ran although the condition failed.
IGNORED = {
    "is no action of this webhook": [],
    "is a log action": [_action(GATE, 1)],
    "is disabled": [_action(GATE, 1, "conditions", disabled=True)],
    "needs a lower order": [_action(GATE, 3, "conditions")],
    "is queued, and only decides": [_action(GATE, 1, "conditions", queue=True)],
    "has a condition itself": [_action(OTHER_GATE, 0, "conditions"), _action(GATE, 1, "conditions", condition=OTHER_GATE)],
    "breaks, because type condition": [_action(GATE, 1, "condition", parameters={**COMPARE, "operator": "regex"})],
    "breaks, because type condition does not": [
        _action(OTHER_GATE, 0, "conditions"),
        _action(GATE, 1, "condition", condition=OTHER_GATE, parameters={**COMPARE, "operator": "regex"}),
    ],
    "breaks, because PHP cannot read the regex 'b'": [_action(GATE, 1, "conditions", parameters=_rows({"input": "a", "operator": "regex", "value": "b"}))],
}


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("reason", IGNORED)
async def test_a_condition_that_would_be_ignored_is_refused(reason: str) -> None:
    gated = _action(GATED, 2)
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [*IGNORED[reason], gated]}))
    created = respx.post(f"{BASE}/actions").mock(return_value=httpx.Response(201, json=gated))
    updated = respx.put(f"{BASE}/actions/{GATED}").mock(return_value=httpx.Response(201, json=gated))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match=reason):
            await svc.create(TOKEN, type="log", parameters={"text": "x"}, order=2, condition=GATE)
        with pytest.raises(ValidationError, match=reason):
            await svc.update(TOKEN, GATED, condition=GATE)
        assert not created.called and not updated.called
        await svc.create(TOKEN, type="log", parameters={"text": "x"}, order=2)
        await svc.update(TOKEN, GATED, condition="")  # takes the condition away
    assert created.called and json.loads(updated.calls[0].request.content)["condition"] == ""


@pytest.mark.asyncio
@respx.mock
async def test_the_uuid_decides_between_a_condition_and_an_action_of_the_same_order() -> None:
    """Live: actions of the same order are listed, and run, by uuid. That of a new one is not known before."""
    saved = [_action(GATE, 2, "conditions"), _action(GATED, 2, "conditions")]
    assert GATE < GATED
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": saved}))
    updated = respx.put(f"{BASE}/actions/{GATED}").mock(return_value=httpx.Response(201, json=saved[1]))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        for refused in (svc.create(TOKEN, type="log", order=2, condition=GATE), svc.update(TOKEN, GATE, condition=GATED)):
            with pytest.raises(ValidationError, match="needs a lower order"):
                await refused
        assert "ignored_conditions" not in (await svc.update(TOKEN, GATED, condition=GATE)).data
    assert updated.called


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("type", ["condition", "conditions"])
async def test_a_condition_that_works_is_accepted(type: str) -> None:
    gate = _action(GATE, 1, type, parameters=COMPARE)
    listing = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [gate, _action(GATED, 2)]}))
    created = respx.post(f"{BASE}/actions").mock(return_value=httpx.Response(201, json=_action("new", 2, condition=GATE)))
    updated = respx.put(f"{BASE}/actions/{GATED}").mock(return_value=httpx.Response(201, json=_action(GATED, 2, condition=GATE)))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        results = [await svc.create(TOKEN, type="log", order=2, condition=GATE), await svc.update(TOKEN, GATED, condition=GATE)]
        for works in ({"condition": OTHER_GATE}, {"queue": True, "delay": 3}):  # its own condition is unknown and ignored; both queued
            listing.mock(return_value=httpx.Response(200, json={"data": [{**gate, **works}, _action(GATED, 2)]}))
            results.append(await svc.update(TOKEN, GATED, condition=GATE, queue=True, delay=3))
        for delay in (None, 2):
            with pytest.raises(ValidationError, match="same delay"):
                await svc.update(TOKEN, GATED, condition=GATE, queue=True, delay=delay)
    assert GATED not in {**results[2].data["ignored_conditions"], **results[3].data.get("ignored_conditions", {})}
    assert all(json.loads(route.calls[0].request.content)["condition"] == GATE for route in (created, updated))
    assert not any("ignored_conditions" in result.data for result in results[:2])


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("decides", ["stop", "continue", "noop"])
async def test_a_condition_behind_another_decides_when_that_one_ends_the_run(decides: str) -> None:
    """Live: when `continue` fails nothing behind it runs. After `noop` or `stop` the action ran, without its own condition."""
    row = {"input": "a", "operator": "eq", "value": "b"}
    first = _action(OTHER_GATE, 0, "conditions", parameters=_rows(row, action=decides))
    saved = [first, _action(GATE, 1, "conditions", parameters=_rows(row), condition=OTHER_GATE), _action(GATED, 2, condition=GATE)]
    listing = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": saved}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        found = (await svc.list(TOKEN)).data.get("ignored_conditions", {})
        listing.mock(return_value=httpx.Response(200, json={"data": [{**action, "queue": True} for action in saved]}))
        queued = (await svc.list(TOKEN)).data["ignored_conditions"]
    assert list(found) == ([] if decides == "continue" else [GATED])
    assert list(queued) == [GATED]  # with all three queued it was never tried live, so it is not called safe


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("decides", ["noop", "stop", "continue"])
async def test_a_condition_cannot_wait_for_itself(decides: str) -> None:
    """Not tried live. At its own turn it has not decided yet, so it runs, and then decides for those behind it."""
    gate = _action(GATE, 1, "conditions", parameters=_rows({"input": "a", "operator": "eq", "value": "b"}, action=decides))
    listing = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [gate]}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match="needs a lower order than this action"):
            await svc.update(TOKEN, GATE, condition=GATE)
        listing.mock(return_value=httpx.Response(200, json={"data": [{**gate, "condition": GATE}, _action(GATED, 2, condition=GATE)]}))
        assert list((await svc.list(TOKEN)).data["ignored_conditions"]) == [GATE]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(("first_does", "named"), [("noop", [GATE, GATED]), ("stop", [GATE]), ("continue", [GATED])])
async def test_three_conditions_in_a_row(first_does: str, named: list[str]) -> None:
    """The first is live (2026-12-24): the second said no, the third was skipped, and what waits for the third ran.

    The others follow from two in a row. Behind a `stop` the second never runs, so the third always decides.
    """
    row = {"input": "a", "operator": "eq", "value": "b"}
    chain = [
        _action(FIRST_GATE, 0, "conditions", parameters=_rows(row, action=first_does)),
        _action(OTHER_GATE, 1, "conditions", parameters=_rows(row), condition=FIRST_GATE),
        _action(GATE, 2, "conditions", parameters=_rows(row), condition=OTHER_GATE),
        _action(GATED, 3, condition=GATE),
    ]
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": chain}))
    async with WebhookHttpClient(api_key="k") as client:
        assert list((await ActionsService(client).list(TOKEN)).data["ignored_conditions"]) == named


@pytest.mark.asyncio
@respx.mock
async def test_a_type_that_webhook_site_does_not_know_gets_the_similar_names() -> None:
    """The reference lacks some types, so webhook.site decides."""
    recording = Path(__file__).parent / "recordings" / "action_types_live.json"
    unknown = next(e for e in json.loads(recording.read_text(encoding="utf-8"))["exchanges"] if e["type"] == "http_request")
    route = respx.post(f"{BASE}/test-action").mock(return_value=httpx.Response(unknown["status"], json=unknown["body"]))
    missing = respx.post(f"{BASE}/actions")
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [_action(GATED, 1)]}))
    changed = respx.put(f"{BASE}/actions/{GATED}")
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        for answers, call in (
            (route, lambda type: svc.test(TOKEN, type=type, parameters={})),
            (missing, lambda type: svc.create(TOKEN, type=type, parameters={})),
            (changed, lambda type: svc.update(TOKEN, GATED, type=type)),
        ):
            answers.mock(return_value=httpx.Response(unknown["status"], json=unknown["body"]))
            with pytest.raises(WebhookApiError, match=r"Invalid action type\)\. The reference has no .* 'http_request'\. Did you mean: http") as refused:
                await call("http_request")
            assert refused.value.status_code == 422
            with pytest.raises(WebhookApiError, match=r"Invalid action type\)$"):
                await call("log")  # one of the reference is not "Did you mean: log"
            # The type is right then: "Did you mean: google_sheets_add_row" would lead to an action that writes.
            for answer, end in (({"success": False, "error": {"message": "Missing parameter: range", "id": ""}}, r"Missing parameter: range\)$"),
                                ({"order": ["The order field is required."]}, r"The order field is required\.\)$")):
                answers.mock(return_value=httpx.Response(422, json=answer))
                with pytest.raises(WebhookApiError, match=end):
                    await call("google_sheets_find_row")


@pytest.mark.asyncio
@respx.mock
async def test_an_update_says_when_a_saved_parameter_is_the_problem() -> None:
    saved = _action(GATED, 1, "http", parameters={"url": "https://example.com/", "headers": {"X-A": "1"}})
    listed = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [saved]}))
    updated = respx.put(f"{BASE}/actions/{GATED}").mock(return_value=httpx.Response(201, json=saved))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match="needs headers as text.* was saved before: pass a new value for it as well, or null"):
            await svc.update(TOKEN, GATED, parameters={"url": "https://example.com/new"})
        with pytest.raises(ValidationError, match="needs headers as text") as given:
            await svc.update(TOKEN, GATED, parameters={"headers": ["X-A: 1"]})
        assert "saved before" not in str(given.value) and not updated.called
        row = {"input": "a", "operator": "eq", "value": "b"}
        for type, before, new, blames, null_works in (
            ("set_variable", {"name": "v", "mode": "date", "date": {"format": "unix"}}, {"date": {"format": "Y-m-d"}}, False, None),
            ("set_variable", {"name": "v", "mode": "random_number", "random_number": {"from": 1, "to": 9}}, {"random_number": {"from": 5}}, False, None),
            ("set_variable", {"name": "v", "mode": "random_number", "random_number": {"from": 1, "to": 9}}, {"random_number": None}, False, None),
            ("conditions", {"conditions": [row], "mode": "any", "action": "noop"}, {"action": "stop"}, True, False),  # null: 422 "Missing parameter: mode"
            ("conditions", {"conditions": [{**row, "operator": "regex"}], "mode": "all", "action": "noop"}, {"action": "stop"}, True, False),
            ("conditions", {"conditions": [row], "mode": "all", "action": "noop"}, {"conditions": [{**row, "operator": "regex"}]}, False, None),
            ("set_variable", {"name": "v", "mode": "random_number", "random_number": [{"from": 1, "to": 9}]}, {"name": "w"}, True, False),  # its mode needs it
        ):
            listed.mock(return_value=httpx.Response(200, json={"data": [_action(GATED, 1, type, parameters=before)]}))
            with pytest.raises(ValidationError) as reason:
                await svc.update(TOKEN, GATED, parameters=new)
            assert ("saved before" in str(reason.value)) is blames and ("or null" in str(reason.value)) is bool(null_works), str(reason.value)
        listed.mock(return_value=httpx.Response(200, json={"data": [saved]}))
        await svc.update(TOKEN, GATED, parameters={"url": "https://example.com/new", "headers": None})
    assert json.loads(updated.calls[0].request.content)["parameters"] == {"url": "https://example.com/new"}


@pytest.mark.asyncio
@respx.mock
async def test_a_broken_action_can_be_disabled_but_not_saved_with_new_parameters() -> None:
    broken = _action(GATE, 1, "condition", parameters={**COMPARE, "operator": "regex"})
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [broken]}))
    updated = respx.put(f"{BASE}/actions/{GATE}").mock(return_value=httpx.Response(201, json=broken))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match="not 'ex'"):
            await svc.update(TOKEN, GATE, parameters={"operator": "ex"})
        with pytest.raises(ValidationError, match="not 'regex'"):
            await svc.update(TOKEN, GATE, parameters={"value": "c"})
        assert not updated.called
        await svc.update(TOKEN, GATE, disabled=True)  # the way to get rid of it
    assert updated.called


@pytest.mark.asyncio
@respx.mock
async def test_saved_actions_that_break_the_url_are_reported() -> None:
    """Live: a URL with this action answers every request with a 500 and stores none."""
    broken = _action(GATED, 1, "http", parameters={"url": "https://example.com/", "headers": {"X-A": "1"}})
    listing = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [broken, _action(GATE, 2)]}))
    respx.put(f"{BASE}/actions/{GATED}").mock(return_value=httpx.Response(201, json=broken))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        found = await svc.list(TOKEN)
        fixed = await svc.update(TOKEN, GATED, parameters={"headers": "X-A: 1"})
        listing.mock(return_value=httpx.Response(200, json={"data": [{**broken, "disabled": True}]}))
        off = await svc.list(TOKEN)
    assert list(found.data["unusable_actions"]) == [GATED] and "headers as text" in found.data["unusable_actions"][GATED]
    assert "500" in found.message and "unusable_actions" in found.message
    assert "unusable_actions" not in fixed.data and "unusable_actions" not in off.data


@pytest.mark.asyncio
@respx.mock
async def test_taking_a_condition_away_says_which_actions_run_without_it() -> None:
    """Live: they keep the id of the deleted or disabled condition, and run every time."""
    saved = [_action(GATE, 1, "conditions"), _action(GATED, 2, condition=GATE)]
    listing = respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": saved}))
    respx.put(f"{BASE}/actions/{GATE}").mock(return_value=httpx.Response(201, json=saved[0]))
    respx.delete(f"{BASE}/actions/{GATE}").mock(return_value=httpx.Response(200, json={}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        fine = [await svc.list(TOKEN), await svc.update(TOKEN, GATE, name="renamed")]
        broken = [
            await svc.update(TOKEN, GATE, disabled=True),
            await svc.update(TOKEN, GATE, order=5),
            await svc.update(TOKEN, GATE, type="log", parameters={"text": "x"}),
        ]
        listing.mock(return_value=httpx.Response(200, json={"data": saved[1:]}))
        broken += [await svc.delete(TOKEN, GATE), await svc.list(TOKEN)]
        listing.mock(return_value=httpx.Response(200, json={"data": [{**saved[1], "disabled": True}]}))
        fine.append(await svc.list(TOKEN))
        listing.mock(return_value=httpx.Response(500))
        fine.append(await svc.delete(TOKEN, GATE))  # deleted, also when the look at the others fails
    assert not any("ignored_conditions" in result.data for result in fine)
    reasons = [result.data["ignored_conditions"][GATED] for result in broken]
    expected = ("is disabled", "needs a lower order", "is a log action", "is no action", "is no action")
    assert all(want in reason and GATE in reason for want, reason in zip(expected, reasons, strict=True)), reasons
    assert all(result.success and "ignored_conditions" in result.message for result in broken)


@pytest.mark.asyncio
@respx.mock
async def test_a_test_in_place_of_an_unknown_action_is_refused() -> None:
    """Live: webhook.site passed over the action_id and the given action, ran the saved ones and said success."""
    respx.get(f"{BASE}/actions").mock(return_value=httpx.Response(200, json={"data": [_action(GATED, 1)]}))
    tested = respx.post(f"{BASE}/test-action").mock(return_value=httpx.Response(200, json={"success": True, "result": {"output": {}}}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = ActionsService(client)
        with pytest.raises(ValidationError, match=f"No custom action '{GATE}'"):
            await svc.test(TOKEN, type="log", parameters={"text": "x"}, action_id=GATE)
        assert not tested.called
        await svc.test(TOKEN, type="log", parameters={"text": "x"}, action_id=GATED)
    assert tested.calls[0].request.url.params["action_id"] == GATED


@pytest.mark.asyncio
@respx.mock
async def test_api_errors_carry_the_servers_validation_message() -> None:
    respx.put(f"{WEBHOOK_SITE_API}/schedules/5").mock(
        return_value=httpx.Response(
            422, json={"success": False, "error": {"message": "Validation error", "validation": {"interval": ["The interval field is required."]}}}
        )
    )
    respx.post(f"{BASE}/test-action").mock(return_value=httpx.Response(422, json={"order": ["The order field is required."]}))
    async with WebhookHttpClient(api_key="k") as client:
        with pytest.raises(WebhookApiError, match="interval: The interval field is required"):
            await client.put("/schedules/5", json_data={"name": "x"})
        with pytest.raises(WebhookApiError, match="order: The order field is required"):
            await client.post(f"/token/{TOKEN}/test-action", json_data={})


@pytest.mark.asyncio
@respx.mock
async def test_check_for_callbacks_matches_identifier_anywhere_in_the_request() -> None:
    respx.get(f"{BASE}/requests").mock(
        return_value=httpx.Response(
            200,
            json={"data": [
                {"uuid": "1", "type": "web", "method": "GET", "url": f"{WEBHOOK_SITE_API}/{TOKEN}?id=probe-7", "headers": {}, "content": ""},
                {"uuid": "2", "type": "dns", "hostname": f"other.{TOKEN}.dnshook.site", "headers": {}},
            ]},
        )
    )
    async with WebhookHttpClient() as client:
        hit = await BugBountyService(client).check_for_callbacks(TOKEN, since_minutes=5, identifier="probe-7")
        miss = await BugBountyService(client).check_for_callbacks(TOKEN, since_minutes=5, identifier="nope")
    assert hit.data["detected"] is True and hit.data["total_callbacks"] == 1
    assert miss.data["detected"] is False


@pytest.mark.asyncio
@respx.mock
async def test_queue_profiles_and_description_verified_live() -> None:
    # Shapes seen live 2026-09-03: POST/PUT need every field; GET /queues/{id} 404s so updates read the list.
    created = respx.post(f"{WEBHOOK_SITE_API}/queues").mock(
        return_value=httpx.Response(200, json={"name": "q", "delay": 0, "amount": 10, "duration": 60, "expiry": 3600, "group_id": None, "id": 7})
    )
    respx.get(f"{WEBHOOK_SITE_API}/queues").mock(
        return_value=httpx.Response(200, json=_page([{"id": 7, "name": "q", "amount": 10, "duration": 60, "expiry": 3600, "delay": 0, "group_id": None}], 1, 1))
    )
    updated = respx.put(f"{WEBHOOK_SITE_API}/queues/7").mock(return_value=httpx.Response(200, json={"id": 7, "amount": 5}))
    respx.delete(f"{WEBHOOK_SITE_API}/queues/7").mock(return_value=httpx.Response(204))
    respx.get(f"{WEBHOOK_SITE_API}/variables").mock(return_value=httpx.Response(200, json={"request.uuid": "x", "request.method": "POST"}))
    action = respx.post(f"{BASE}/actions").mock(return_value=httpx.Response(201, json={"uuid": "a1", "queue": True, "queue_id": 7}))
    async with WebhookHttpClient(api_key="k") as client:
        svc = AccountService(client)
        assert (await svc.create_queue("q", 10, 60, 3600)).data["queue"]["id"] == 7
        assert (await svc.update_queue(7, amount=5)).success is True
        assert (await svc.list_queues()).data["queues"][0]["name"] == "q"
        assert (await svc.delete_queue(7)).success is True
        assert await svc.live_variables() == ["request.method", "request.uuid"]
        await ActionsService(client).create(TOKEN, type="log", parameters={"text": "x"}, order=1, queue=True, queue_id=7)
    assert json.loads(created.calls[0].request.content) == {"name": "q", "amount": 10, "duration": 60, "expiry": 3600, "delay": 0}
    assert json.loads(updated.calls[0].request.content) == {"name": "q", "amount": 5, "duration": 60, "expiry": 3600, "delay": 0}
    assert json.loads(action.calls[0].request.content)["queue_id"] == 7
    assert WebhookConfig(description="label").to_payload() == {"description": "label"}


def test_generate_oob_payloads_dispatches() -> None:
    svc = BugBountyService(client=None)  # type: ignore[arg-type]
    assert "callback_payloads" in svc.generate_oob_payloads(TOKEN, "ssrf").data
    assert svc.generate_oob_payloads(TOKEN, "xss").success is True
    canary = svc.generate_oob_payloads(TOKEN, "canary", canary_type="dns")
    assert canary.success is True
    assert svc.generate_oob_payloads(TOKEN, "bogus").success is False


# --- tools ----------------------------------------------------------------------


class _Ctx:
    def __init__(self, app) -> None:
        self.request_context = type("RC", (), {"lifespan_context": app})()


async def _call(tool_name: str, **kwargs):
    import server

    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert tool_name in tools
    fn = server.mcp._tool_manager.get_tool(tool_name).fn  # type: ignore[attr-defined]
    return await fn(**kwargs)


@pytest.mark.asyncio
async def test_manage_tools_validate_required_arguments() -> None:
    from unittest.mock import MagicMock

    from models.app_context import AppContext

    fields = ("client", "webhooks", "requests", "bounty", "account", "actions", "schedules", "databases")
    app = AppContext(**{name: MagicMock(name=name) for name in fields})  # never reached when validation fails
    ctx = _Ctx(app)
    missing_type = await _call("manage_custom_actions", webhook_token=TOKEN, action="create", ctx=ctx)
    assert missing_type["success"] is False and "type is required" in missing_type["message"]
    bad_id = await _call("manage_groups", action="delete", ctx=ctx, group_id=0)
    assert bad_id["success"] is False and "group_id" in bad_id["message"]
    no_body = await _call("send_requests", webhook_token=TOKEN, ctx=ctx)
    assert no_body["success"] is False and "payloads" in no_body["message"]
    nothing = await _call("update_request", webhook_token=TOKEN, request_id="r1", ctx=ctx)
    assert nothing["success"] is False and "note" in nothing["message"]
    for service in (app.actions, app.account, app.requests):
        assert not service.method_calls
