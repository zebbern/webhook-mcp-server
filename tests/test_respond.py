"""respond_to_next_request: the whcli forward mechanism, verified live.

Facts encoded here: POST /token ignores `listen` (only PUT sets it); a held
request is answered with PUT /request/{id}/response, which returns
{"status": 2} when delivered and {"status": 1} when nobody was waiting
(2026-12-22; until late October 2026 these were 3 and 2).
"""

from __future__ import annotations

import asyncio
import base64
import json
from email.utils import formatdate
from typing import Any

import anyio
import httpx
import pytest
import respx

from models.schemas import ToolResult, WebhookConfig
from services.request_service import RequestService
from services.webhook_service import WebhookService
from tests.test_realtime import FakeSocket, _announce, _event, _factory, _inbox, _rate_limited, _subscribed, _until, _web, fast_waits  # noqa: F401
from utils.http_client import WEBHOOK_SITE_API, WebhookHttpClient

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
BASE = f"{WEBHOOK_SITE_API}/token/{TOKEN}"
CALLED_AT = 1_788_000_000  # webhook.site's clock when a call begins
TOKEN_OBJECT = {"uuid": TOKEN, "default_status": 203, "default_content": "keep", "timeout": 0, "listen": 0, "cors": False, "actions": False}


@pytest.mark.asyncio
@respx.mock
async def test_answers_the_held_request_and_restores_listen() -> None:
    respx.get(BASE).mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    token_put = respx.put(BASE).mock(return_value=httpx.Response(200, json={**TOKEN_OBJECT, "listen": 10}))
    respx.get(f"{BASE}/requests").mock(return_value=httpx.Response(200, json={"data": [_web("old")]}))
    answer = respx.put(f"{BASE}/request/new/response").mock(return_value=httpx.Response(200, json={"status": 2}))
    respx.get(f"{BASE}/request/new").mock(return_value=httpx.Response(200, json=_web("new")))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        FakeSocket.instances[-1].push({"request": {"uuid": "new"}, "variables": {}})

    async with WebhookHttpClient(api_key="k") as client:
        service = RequestService(client, socket_factory=_factory())
        task = asyncio.create_task(deliver())
        result = await service.respond_to_next_request(
            TOKEN, status=299, content='{"ok":true}', headers={"X-Test": "1"}, timeout_seconds=5
        )
        await task
    assert result.success is True and result.data["answered"] is True
    assert result.data["request"]["uuid"] == "new" and result.data["listened_via"] == "socket"
    sent = json.loads(answer.calls[0].request.content)
    assert base64.b64decode(sent["content"]) == b'{"ok":true}' and sent["status"] == 299 and sent["headers"] == {"X-Test": "1"}
    # listen raised to 10 with the other settings preserved, then restored to 0
    bodies = [json.loads(c.request.content) for c in token_put.calls]
    assert bodies[0]["listen"] == 10 and bodies[0]["default_status"] == 203 and bodies[0]["default_content"] == "keep"
    assert bodies[-1]["listen"] == 0
    assert FakeSocket.instances[-1].disconnected is True


@pytest.mark.asyncio
@respx.mock
async def test_reports_when_the_request_was_no_longer_waiting() -> None:
    respx.get(BASE).mock(return_value=httpx.Response(200, json={**TOKEN_OBJECT, "listen": 10}))
    respx.put(BASE).mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    respx.get(f"{BASE}/requests").mock(return_value=httpx.Response(200, json={"data": []}))
    respx.put(f"{BASE}/request/late/response").mock(return_value=httpx.Response(200, json={"status": 1}))
    respx.get(f"{BASE}/request/late").mock(return_value=httpx.Response(200, json=_web("late")))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        FakeSocket.instances[-1].push({"request": {"uuid": "late"}})

    async with WebhookHttpClient(api_key="k") as client:
        service = RequestService(client, socket_factory=_factory())
        task = asyncio.create_task(deliver())
        result = await service.respond_to_next_request(TOKEN, timeout_seconds=1)
        await task
    assert result.success is False and result.data["set_response_status"] == 1
    assert result.data["timeout"] is True and result.data["request"]["uuid"] == "late"
    # 10 seconds is the maximum, so "use a longer listen_seconds" would be useless advice here.
    assert "no longer waiting" in result.message and "longer listen_seconds" not in result.message


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("status,delivered", [(3, True), (2, True), (1, False), (7, None), (None, None)])
async def test_update_request_reads_the_set_response_status(status: int | None, delivered: bool | None) -> None:
    respx.put(f"{BASE}/request/r1/response").mock(return_value=httpx.Response(200, json={"status": status}))
    async with WebhookHttpClient(api_key="k") as client:
        result = await RequestService(client).update_request(TOKEN, "r1", response_content="ok")
    assert result.data["response_delivered"] is delivered and result.data["response_api_status"] == status


@pytest.mark.asyncio
@respx.mock
async def test_falls_back_to_fast_polling_without_a_socket() -> None:
    respx.get(BASE).mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    respx.put(BASE).mock(return_value=httpx.Response(200, json=TOKEN_OBJECT))
    respx.get(f"{BASE}/requests").mock(
        side_effect=[httpx.Response(200, json={"data": []}), httpx.Response(200, json={"data": [_web("polled")]})]
    )
    respx.put(f"{BASE}/request/polled/response").mock(return_value=httpx.Response(200, json={"status": 2}))
    respx.get(f"{BASE}/request/polled").mock(return_value=httpx.Response(200, json=_web("polled")))
    async with WebhookHttpClient() as client:
        result = await RequestService(client, socket_factory=_factory(fail_connect=True)).respond_to_next_request(
            TOKEN, timeout_seconds=5
        )
    assert result.success is True and result.data["listened_via"] == "poll"


class _Site:
    """webhook.site as seen live: a PUT replaces all settings, a web request is held while
    `listen` is on, and a reply to anything else answers status 1."""

    def __init__(self) -> None:
        self.settings: dict[str, Any] = dict(TOKEN_OBJECT)
        self.listened: list[int] = []
        self.events: list[dict[str, Any]] = []
        self.late: list[dict[str, Any]] = []  # made just before the call, listed only after the first look
        self.held: set[str] = set()
        self.replied: list[str] = []
        self.limited = False
        clock = {"date": formatdate(CALLED_AT, usegmt=True)}
        respx.get(BASE).mock(side_effect=lambda _: httpx.Response(200, headers=clock, json=self.settings))
        respx.put(BASE).mock(side_effect=self._save)
        respx.get(f"{BASE}/requests").mock(side_effect=self._list)
        respx.put(url__regex=rf"{BASE}/request/\w+/response").mock(side_effect=self._reply)
        respx.get(url__regex=rf"{BASE}/request/\w+$").mock(side_effect=self._one)

    def _save(self, request: httpx.Request) -> httpx.Response:
        self.settings = {"uuid": TOKEN, "listen": 0, "default_status": 200, "default_content": "", **json.loads(request.content)}
        self.listened.append(self.settings["listen"])
        return httpx.Response(200, json=self.settings)

    def _list(self, request: httpx.Request) -> httpx.Response:
        if self.limited:
            return _rate_limited(38)
        page = _inbox(self.events)(request)
        self.events += self.late
        self.late = []
        return page

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.replied.append(request.url.path.split("/")[-2])
        return httpx.Response(200, json={"status": 2 if self.replied[-1] in self.held else 1})

    def _one(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(e for e in self.events if e["uuid"] == request.url.path.split("/")[-1]))

    def arrive(self, kind: str, number: int, announced: bool = True) -> None:
        self.events.append(_made(kind, number))
        if kind == "web" and self.settings["listen"]:
            self.held.add(f"web{number}")
        if announced:
            _announce(f"{kind}{number}")


def _made(kind: str, number: int, seconds: int = 0) -> dict[str, Any]:
    return {**_event(kind, number), "sorting": (CALLED_AT + seconds) * 1_000_000 + number}


async def _respond(factory: Any = None, timeout_seconds: int = 2) -> ToolResult:
    async with WebhookHttpClient(api_key="k") as client:
        return await RequestService(client, socket_factory=factory or _factory()).respond_to_next_request(TOKEN, timeout_seconds=timeout_seconds)


@pytest.mark.asyncio
@respx.mock
async def test_answers_a_request_that_came_in_while_the_socket_connected(fast_waits: None) -> None:
    site = _Site()

    class SlowSocket(FakeSocket):
        async def connect(self, url: str, transports: list[str] | None = None) -> None:
            site.arrive("web", 1, announced=False)
            await super().connect(url, transports)

    result = await _respond(SlowSocket)
    assert result.success is True and result.data["request"]["uuid"] == "web1" and result.data["listened_via"] == "socket"
    assert site.listened == [10, 0]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("socket_works", [True, False])
async def test_only_a_request_that_can_be_answered_ends_the_wait(fast_waits: None, socket_works: bool) -> None:
    site = _Site()
    site.late = [_made("web", 1)]

    async def deliver() -> None:
        await _until(lambda: site.listened and (FakeSocket.instances or not socket_works))
        await asyncio.sleep(0.1)
        site.arrive("dns", 2, socket_works)
        site.arrive("email", 3, socket_works)
        site.arrive("web", 4, socket_works)
        site.held.clear()  # a caller that gave up at once, before it tried again
        await asyncio.sleep(0.2)
        site.arrive("web", 5, socket_works)

    task = asyncio.create_task(deliver())
    result = await _respond(_factory(fail_connect=not socket_works), timeout_seconds=5)
    await task
    assert result.success is True and result.data["request"]["uuid"] == "web5"


@pytest.mark.asyncio
@respx.mock
async def test_a_request_nobody_waits_for_is_named_when_no_other_comes(fast_waits: None) -> None:
    site = _Site()
    site.late = [_made("web", 1)]

    async def deliver() -> None:
        await _until(lambda: site.replied)
        site.arrive("email", 2)  # nobody waits for a reply to it, and nobody asks about it

    task = asyncio.create_task(deliver())
    result = await _respond(timeout_seconds=1)
    await task
    assert site.replied == ["web1", "email2"]
    assert result.success is False and "no longer waiting" in result.message and result.data["request"]["uuid"] == "web1"


@pytest.mark.asyncio
@respx.mock
async def test_an_old_request_that_moves_up_after_a_deletion_is_left_alone(fast_waits: None) -> None:
    site = _Site()
    site.events = [_made("web", number, seconds=-3600) for number in range(1, 7)]

    async def delete_newest() -> None:
        await _subscribed()
        site.events.pop()

    task = asyncio.create_task(delete_newest())
    result = await _respond(timeout_seconds=1)
    await task
    assert result.data["timeout"] is True and result.data["request"] is None and site.replied == []


@pytest.mark.asyncio
@respx.mock
async def test_the_first_of_two_requests_is_the_next_one(fast_waits: None) -> None:
    site = _Site()

    async def deliver() -> None:
        await _until(lambda: site.listened)
        site.arrive("web", 1, announced=False)
        site.arrive("web", 2, announced=False)

    task = asyncio.create_task(deliver())
    result = await _respond(_factory(fail_connect=True), timeout_seconds=3)
    await task
    assert result.success is True and site.replied == ["web1"]


@pytest.mark.asyncio
@respx.mock
async def test_a_rate_limited_list_does_not_end_the_call(fast_waits: None) -> None:
    site = _Site()

    async def deliver() -> None:
        await _subscribed()
        site.limited = True
        await asyncio.sleep(0.3)
        site.arrive("web", 1)

    task = asyncio.create_task(deliver())
    result = await _respond()
    await task
    assert result.success is True


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("while_", ["raising listen", "connecting", "waiting"])
async def test_a_cancelled_call_turns_listen_off_again(while_: str) -> None:
    site = _Site()
    scope = anyio.CancelScope()  # the way the MCP SDK cancels a call

    async def save(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)  # a real call can be cancelled as well
        answer = site._save(request)
        if while_ == "raising listen" and not scope.cancel_called:
            scope.cancel()
            await asyncio.sleep(5)
        return answer

    class SlowSocket(FakeSocket):
        async def connect(self, url: str, transports: list[str] | None = None) -> None:
            if while_ == "connecting":
                scope.cancel()
                await asyncio.sleep(5)
            await super().connect(url, transports)
            asyncio.get_running_loop().call_later(0.1, scope.cancel)

    respx.put(BASE).mock(side_effect=save)
    async with WebhookHttpClient(api_key="k") as client:
        with scope:
            await RequestService(client, socket_factory=SlowSocket).respond_to_next_request(TOKEN, timeout_seconds=5)
    assert scope.cancelled_caught and site.listened == [10, 0]
    assert all(socket.disconnected for socket in FakeSocket.instances)


@pytest.mark.asyncio
@respx.mock
async def test_settings_changed_during_the_wait_are_kept(fast_waits: None) -> None:
    site = _Site()

    async def configure() -> None:
        await _subscribed()
        site.settings = {**site.settings, "default_status": 503, "default_content": "new"}
        site.arrive("web", 1)

    task = asyncio.create_task(configure())
    result = await _respond()
    await task
    assert result.success is True
    assert (site.settings["listen"], site.settings["default_status"], site.settings["default_content"]) == (0, 503, "new")


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("trouble,listen", [("reading fails", 0), ("saving fails", 10), ("someone sets it to 5", 5)])
async def test_listen_after_a_call_that_could_not_simply_restore_it(fast_waits: None, trouble: str, listen: int) -> None:
    site = _Site()

    async def interfere() -> None:
        await _subscribed()
        if trouble == "reading fails":
            respx.get(BASE).mock(return_value=httpx.Response(502, text="Bad Gateway"))
        elif trouble == "saving fails":
            respx.put(BASE).mock(return_value=httpx.Response(502, text="Bad Gateway"))
        else:
            site.settings = {**site.settings, "listen": 5}
        site.arrive("web", 1)

    task = asyncio.create_task(interfere())
    result = await _respond()
    await task
    assert result.success is True and site.settings["listen"] == listen and site.settings["default_status"] == 203
    assert ("configure_webhook(listen=0)" in result.message) is (trouble == "saving fails")


@pytest.mark.asyncio
@respx.mock
async def test_an_outage_that_ends_the_call_says_that_listen_is_left_on(fast_waits: None) -> None:
    site = _Site()

    async def go_down() -> None:
        await _until(lambda: site.listened)
        for route in (respx.get(BASE), respx.put(BASE), respx.get(f"{BASE}/requests")):
            route.mock(return_value=httpx.Response(502, text="Bad Gateway"))

    task = asyncio.create_task(go_down())
    result = await _respond(_factory(fail_connect=True))
    await task
    assert result.success is False and "502" in result.message and "configure_webhook(listen=0)" in result.message


@pytest.mark.asyncio
@respx.mock
async def test_configure_create_sets_listen_with_a_follow_up_put() -> None:
    respx.post(f"{WEBHOOK_SITE_API}/token").mock(return_value=httpx.Response(201, json={"uuid": TOKEN, "listen": 0}))
    put = respx.put(BASE).mock(return_value=httpx.Response(200, json={"uuid": TOKEN, "listen": 5}))
    async with WebhookHttpClient(api_key="k") as client:
        result = await WebhookService(client).configure(WebhookConfig(listen=5, default_status=201))
    assert put.called and json.loads(put.calls[0].request.content) == {"default_status": 201, "listen": 5}
    assert result.data["listen"] == 5
