"""Offline tests for socket-first waiting with polling as a backstop.

Shapes seen live on 2026-12-22: a socket event carries only the uuid
({"request": {"uuid": ...}, "variables": {}}), and the API can answer 404 for
that uuid, or leave it out of the list, for about a second.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
import respx

from services.request_service import RequestService
from utils.http_client import WEBHOOK_SITE_API, WebhookHttpClient
from utils.realtime import CREATED_EVENT, SocketWaiter

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
BASE = f"{WEBHOOK_SITE_API}/token/{TOKEN}"


class FakeSocket:
    """Minimal python-socketio AsyncClient stand-in."""

    instances: list["FakeSocket"] = []

    def __init__(self, fail_connect: bool = False) -> None:
        self.handlers: dict[str, Any] = {}
        self.emitted: list[tuple[str, Any]] = []
        self.connected = False
        self.disconnected = False
        self.fail_connect = fail_connect
        FakeSocket.instances.append(self)

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def connect(self, url: str, transports: list[str] | None = None) -> None:
        if self.fail_connect:
            raise ConnectionError("no socket")
        self.connected = True
        await self.handlers["connect"]()

    async def emit(self, event: str, data: Any) -> None:
        self.emitted.append((event, data))

    async def disconnect(self) -> None:
        self.disconnected = True

    def push(self, payload: dict[str, Any]) -> None:
        self.handlers[CREATED_EVENT](f"private-token.{TOKEN}", payload)


def _factory(**kwargs):
    return lambda: FakeSocket(**kwargs)


def _web(uuid: str) -> dict[str, Any]:
    return {"uuid": uuid, "type": "web", "method": "POST", "content": "{}"}


def _event(kind: str, number: int) -> dict[str, Any]:
    return {
        "uuid": f"{kind}{number}", "type": kind, "sorting": number, "created_at": f"2026-12-22 10:00:{number:02}",
        "headers": {"subject": [f"Mail {number}"], "from": ["a@example.com"]} if kind == "email" else {},
        "text_content": f"https://example.com/verify?token={number}" if kind == "email" else None,
    }


def _inbox(events: list[dict[str, Any]]):
    """The list endpoint as seen live: newest first, one page, `query=type:x` as a filter."""

    def answer(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        kind = params.get("query", "").removeprefix("type:")
        page = [event for event in events if not kind or event["type"] == kind]
        page.sort(key=lambda event: event["sorting"], reverse=params.get("sorting") == "newest")
        return httpx.Response(200, json={"data": page[: int(params["per_page"])]})

    return answer


def _announce(uuid: str) -> None:
    FakeSocket.instances[-1].push({"request": {"uuid": uuid}, "variables": {}})


@pytest.fixture
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import request_service

    monkeypatch.setattr(request_service, "POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(request_service, "SOCKET_POLL_INTERVAL_SECONDS", 0.2)
    monkeypatch.setattr(request_service, "LATEST_RETRY_SECONDS", 0.01)


@pytest.fixture(autouse=True)
def _reset_fakes() -> None:
    FakeSocket.instances.clear()


@pytest.mark.asyncio
async def test_socket_waiter_subscribes_with_api_key_only_when_set() -> None:
    with_key = SocketWaiter(TOKEN, "secret", factory=_factory())
    assert await with_key.start(timeout=1) is True
    assert FakeSocket.instances[-1].emitted == [
        ("subscribe", {"channel": f"private-token.{TOKEN}", "auth": {"headers": {"Api-Key": "secret"}}})
    ]
    await with_key.close()
    assert FakeSocket.instances[-1].disconnected is True

    without = SocketWaiter(TOKEN, None, factory=_factory())
    assert await without.start(timeout=1) is True
    assert FakeSocket.instances[-1].emitted[0][1]["auth"] == {"headers": {}}
    await without.close()


@pytest.mark.asyncio
async def test_socket_waiter_knows_what_was_announced_but_not_read() -> None:
    waiter = SocketWaiter(TOKEN, None, factory=_factory())
    await waiter.start(timeout=1)
    assert not waiter.unread and await waiter.next(timeout=0) is None
    FakeSocket.instances[-1].push({"uuid": "a"})
    assert waiter.unread
    assert await waiter.next(timeout=0) == {"uuid": "a"} and not waiter.unread
    FakeSocket.instances[-1].handlers["disconnect"]("transport close")
    assert not waiter.connected and not waiter.unread


@pytest.mark.asyncio
async def test_socket_waiter_reports_unavailable_without_raising() -> None:
    assert await SocketWaiter(TOKEN, None, factory=_factory(fail_connect=True)).start(timeout=1) is False

    def broken_factory():
        raise ImportError("python-socketio missing")

    assert await SocketWaiter(TOKEN, None, factory=broken_factory).start(timeout=1) is False


@pytest.mark.asyncio
@respx.mock
async def test_wait_for_request_returns_on_socket_event_without_polling() -> None:
    listing = respx.get(f"{BASE}/requests").mock(return_value=httpx.Response(200, json={"data": [_web("old")]}))
    fetch = respx.get(f"{BASE}/request/new").mock(return_value=httpx.Response(200, json=_web("new")))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        FakeSocket.instances[-1].push({"uuid": "new", "type": "web"})

    async with WebhookHttpClient(api_key="k") as client:
        service = RequestService(client, socket_factory=_factory())
        task = asyncio.create_task(deliver())
        result = await service.wait_for_request(TOKEN, timeout_seconds=5)
        await task
    assert result.success is True
    assert result.data["source"] == "socket"
    assert result.data["request"]["uuid"] == "new"
    assert listing.call_count == 1 and fetch.called
    assert FakeSocket.instances[-1].disconnected is True


@pytest.mark.asyncio
@respx.mock
async def test_wait_for_email_ignores_events_for_seen_or_other_types() -> None:
    respx.get(f"{BASE}/requests").mock(return_value=httpx.Response(200, json={"data": [{"uuid": "old", "type": "email"}]}))
    respx.get(f"{BASE}/request/web2").mock(return_value=httpx.Response(200, json=_web("web2")))
    mail = {"uuid": "m1", "type": "email", "headers": {"subject": ["Hi"], "from": ["a@b"]}, "text_content": "code 123456"}
    respx.get(f"{BASE}/request/m1").mock(return_value=httpx.Response(200, json=mail))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        sock = FakeSocket.instances[-1]
        sock.push({"uuid": "old"})
        sock.push({"uuid": "web2"})
        sock.push({"uuid": "m1"})

    async with WebhookHttpClient() as client:
        service = RequestService(client, socket_factory=_factory())
        task = asyncio.create_task(deliver())
        result = await service.wait_for_email(TOKEN, timeout_seconds=5)
        await task
    assert result.data["source"] == "socket"
    assert result.data["email"]["subject"] == "Hi"
    assert result.data["email"]["verification_codes"] == ["123456"]


@pytest.mark.asyncio
@respx.mock
async def test_wait_for_request_falls_back_to_polling_when_socket_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import request_service

    monkeypatch.setattr(request_service, "POLL_INTERVAL_SECONDS", 0.05)
    listing = respx.get(f"{BASE}/requests").mock(
        side_effect=[
            httpx.Response(200, json={"data": [_web("old")]}),
            httpx.Response(200, json={"data": [_web("old")]}),
            httpx.Response(200, json={"data": [_web("fresh"), _web("old")]}),
        ]
    )
    async with WebhookHttpClient() as client:
        service = RequestService(client, socket_factory=_factory(fail_connect=True))
        result = await service.wait_for_request(TOKEN, timeout_seconds=5)
    assert result.data["source"] == "poll"
    assert result.data["request"]["uuid"] == "fresh"
    assert listing.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_wait_for_request_times_out_and_return_existing_short_circuits() -> None:
    respx.get(f"{BASE}/requests").mock(return_value=httpx.Response(200, json={"data": [_web("old")]}))
    async with WebhookHttpClient() as client:
        service = RequestService(client, socket_factory=_factory())
        existing = await service.wait_for_request(TOKEN, timeout_seconds=1, return_existing=True)
        timed_out = await service.wait_for_request(TOKEN, timeout_seconds=1)
    assert existing.data["source"] == "existing" and existing.data["waited"] is False
    assert timed_out.success is False and timed_out.data["timeout"] is True


# --- nothing that arrived may be lost ----------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_an_announced_email_that_cannot_be_read_yet_is_found_by_the_polls(fast_waits: None) -> None:
    events = [_event("web", 1)]
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox(events))
    lookup = respx.get(f"{BASE}/request/email2").mock(return_value=httpx.Response(404, json={}))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        _announce("email2")
        await asyncio.sleep(0.1)
        events.append(_event("email", 2))

    async with WebhookHttpClient() as client:
        task = asyncio.create_task(deliver())
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=2)
        await task
    assert result.success is True and result.data["email"]["uuid"] == "email2"
    assert result.data["source"] == "poll" and lookup.called


@pytest.mark.asyncio
@respx.mock
async def test_an_email_from_before_the_subscription_is_not_hidden_by_a_later_event(fast_waits: None) -> None:
    events = [_event("web", 1)]
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox(events))
    respx.get(f"{BASE}/request/web3").mock(return_value=httpx.Response(200, json=_event("web", 3)))

    async def deliver() -> None:
        await asyncio.sleep(0.05)
        events.append(_event("email", 2))  # captured before the socket was subscribed: never announced
        events.append(_event("web", 3))
        _announce("web3")

    async with WebhookHttpClient() as client:
        task = asyncio.create_task(deliver())
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=2)
        await task
    assert result.success is True and result.data["email"]["uuid"] == "email2"


@pytest.mark.asyncio
@respx.mock
async def test_the_wait_looks_once_more_before_giving_up(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import request_service

    monkeypatch.setattr(request_service, "SOCKET_POLL_INTERVAL_SECONDS", 30.0)
    events = [_event("web", 1)]
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox(events))

    async def slow_lookup(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.4)  # ends after the deadline
        return httpx.Response(200, json=_event("web", 3))

    respx.get(f"{BASE}/request/web3").mock(side_effect=slow_lookup)

    async def deliver() -> None:
        await asyncio.sleep(0.8)
        events.extend([_event("email", 2), _event("web", 3)])
        _announce("web3")

    async with WebhookHttpClient() as client:
        task = asyncio.create_task(deliver())
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=1)
        await task
    assert result.success is True and result.data["email"]["uuid"] == "email2"


@pytest.mark.asyncio
@respx.mock
async def test_an_event_announced_while_the_last_one_was_read_is_not_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import request_service

    monkeypatch.setattr(request_service, "SOCKET_POLL_INTERVAL_SECONDS", 30.0)
    monkeypatch.setattr(request_service, "LATEST_RETRY_SECONDS", 0.5)
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox([_event("web", 1)]))  # too slow to show the email at all

    async def slow_lookup(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)  # ends after the deadline
        return httpx.Response(200, json=_event("web", 3))

    respx.get(f"{BASE}/request/web3").mock(side_effect=slow_lookup)
    respx.get(f"{BASE}/request/email4").mock(return_value=httpx.Response(200, json=_event("email", 4)))

    async def deliver() -> None:
        await asyncio.sleep(0.8)
        _announce("web3")
        await asyncio.sleep(0.1)
        _announce("email4")

    async with WebhookHttpClient() as client:
        task = asyncio.create_task(deliver())
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=1)
        await task
    assert result.success is True and result.data["email"]["uuid"] == "email4" and result.data["source"] == "socket"


def _rate_limited(retry_after: int) -> httpx.Response:
    """The list once its 120 calls a minute are used up; an event by id still came then (live, 2026-12-22)."""
    body = {"success": False, "error": {"message": "This request has been rate limited", "id": ""}}
    return httpx.Response(429, headers={"retry-after": str(retry_after)}, json=body)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("retry_after", [5, 38])  # waited out by the client, and too long for that
async def test_a_rate_limited_list_does_not_hide_what_the_socket_announces(fast_waits: None, retry_after: int) -> None:
    listing = respx.get(f"{BASE}/requests").mock(
        side_effect=lambda _: _rate_limited(retry_after) if listing.call_count else httpx.Response(200, json={"data": [], "total": 0})
    )
    respx.get(f"{BASE}/request/email2").mock(return_value=httpx.Response(200, json=_event("email", 2)))

    async def deliver() -> None:
        await asyncio.sleep(0.5)  # the first poll was at 0.2 s
        _announce("email2")

    async with WebhookHttpClient() as client:
        start = time.perf_counter()
        task = asyncio.create_task(deliver())
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=3)
        await task
    assert result.success is True and result.data["email"]["uuid"] == "email2" and result.data["source"] == "socket"
    assert time.perf_counter() - start < 2.0 and listing.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_a_rate_limit_does_not_end_the_wait(fast_waits: None) -> None:
    page = {"data": [_event("email", 2)], "total": 1}
    answers = [httpx.Response(200, json={"data": [], "total": 0}), *(_rate_limited(1) for _ in range(3)), httpx.Response(200, json=page)]
    respx.get(f"{BASE}/requests").mock(side_effect=answers)
    async with WebhookHttpClient() as client:
        result = await RequestService(client, socket_factory=_factory(fail_connect=True)).wait_for_email(TOKEN, timeout_seconds=10)
    assert result.success is True and result.data["source"] == "poll"


@pytest.mark.asyncio
@respx.mock
async def test_newer_events_of_other_types_do_not_hide_an_email() -> None:
    events = [_event("web", 1), _event("email", 2), *(_event("dns", n) for n in range(3, 28))]
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox(events))
    async with WebhookHttpClient() as client:
        service = RequestService(client, socket_factory=_factory())
        email = await service.wait_for_email(TOKEN, timeout_seconds=1, return_existing=True)
        web = await service.wait_for_request(TOKEN, timeout_seconds=1, request_type="web", return_existing=True)
        link_source = await service._load_follow_request(TOKEN, None)
    assert email.data["source"] == "existing" and email.data["email"]["uuid"] == "email2"
    assert web.data["source"] == "existing" and web.data["request"]["uuid"] == "web1"
    assert link_source is not None and link_source["uuid"] == "email2"


@pytest.mark.asyncio
@respx.mock
async def test_timeout_names_the_email_that_was_already_there() -> None:
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox([_event("email", 1), _event("email", 2), _event("web", 3)]))
    async with WebhookHttpClient() as client:
        service = RequestService(client, socket_factory=_factory())
        result = await service.wait_for_email(TOKEN, timeout_seconds=1)
        nothing = await service.wait_for_request(TOKEN, timeout_seconds=1, request_type="dns")
    assert result.success is False and result.data["timeout"] is True
    assert "One from 2026-12-22 10:00:02 UTC was already there" in result.message and "return_existing=true" in result.message
    assert result.data["already_there"] == {"request_id": "email2", "created_at": "2026-12-22 10:00:02"}
    assert nothing.message == "Timeout: No request of type 'dns' received within 1 seconds"
    assert "already_there" not in nothing.data


@pytest.mark.asyncio
@respx.mock
async def test_an_old_event_that_moves_up_after_a_deletion_is_not_new(fast_waits: None) -> None:
    events = [_event("web", n) for n in range(1, 9)]  # more than one page
    respx.get(f"{BASE}/requests").mock(side_effect=_inbox(events))

    async def delete_newest() -> None:
        await asyncio.sleep(0.1)
        del events[-3:]

    async with WebhookHttpClient() as client:
        task = asyncio.create_task(delete_newest())
        result = await RequestService(client, socket_factory=_factory()).wait_for_request(TOKEN, timeout_seconds=1)
        await task
    assert result.success is False and result.data["timeout"] is True


@pytest.mark.asyncio
@respx.mock
async def test_a_failing_last_look_is_an_error_not_a_timeout() -> None:
    respx.get(f"{BASE}/requests").mock(side_effect=[httpx.Response(200, json={"data": []}), httpx.Response(500, text="oops")])
    async with WebhookHttpClient() as client:
        result = await RequestService(client, socket_factory=_factory()).wait_for_email(TOKEN, timeout_seconds=1)
    assert result.success is False and "API error during polling" in result.message and "500" in result.message
