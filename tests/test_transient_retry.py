"""A dropped connection before any response is retried once for idempotent calls, never for POST.

Seen live on 2026-09-03: one GET /token/{id}/requests in a 108-call run failed with
"Server disconnected without sending a response"; the next call worked.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from utils.http_client import WEBHOOK_SITE_API, WebhookApiError, WebhookHttpClient

TOKEN = "550e8400-e29b-41d4-a716-446655440000"


@pytest.mark.asyncio
@respx.mock
async def test_get_retries_once_after_a_dropped_connection() -> None:
    route = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}")
    route.side_effect = [httpx.RemoteProtocolError("Server disconnected without sending a response."),
                         httpx.Response(200, json={"uuid": TOKEN})]
    async with WebhookHttpClient() as client:
        data = await client.get(f"/token/{TOKEN}")
    assert data["uuid"] == TOKEN
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_get_gives_up_after_the_second_drop() -> None:
    route = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}")
    route.side_effect = [httpx.RemoteProtocolError("dropped"), httpx.RemoteProtocolError("dropped again")]
    async with WebhookHttpClient() as client:
        with pytest.raises(WebhookApiError):
            await client.get(f"/token/{TOKEN}")
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_downloads_retry_once_after_a_dropped_connection_too() -> None:
    route = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}/requests/export")
    route.side_effect = [httpx.ReadError("dropped"), httpx.Response(200, text="uuid\n1\n")]
    async with WebhookHttpClient() as client:
        body = await client.get_raw(f"/token/{TOKEN}/requests/export", accept="text/csv")
    assert body.text == "uuid\n1\n" and route.call_count == 2

    route.side_effect = httpx.Response(404, json={})
    async with WebhookHttpClient() as client:
        with pytest.raises(WebhookApiError):
            await client.get_raw(f"/token/{TOKEN}/requests/export", accept="text/csv")
    assert route.call_count == 3  # an answer, even a bad one, is not retried


@pytest.mark.asyncio
@respx.mock
async def test_a_lost_connection_is_no_verdict_on_an_action_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """scripts/verify_action_types.py writes the verdict into the reference."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "scripts"))
    import verify_action_types

    monkeypatch.setattr(verify_action_types.asyncio, "sleep", AsyncMock())
    recorded = json.loads(verify_action_types.RECORDING.read_text(encoding="utf-8"))["exchanges"]
    refused = next(exchange["body"] for exchange in recorded if exchange["type"] == "not_a_real_type")
    route = respx.post(f"{WEBHOOK_SITE_API}/token/{TOKEN}/test-action").mock(
        side_effect=[httpx.ReadError(""), httpx.ReadError(""), httpx.Response(422, json=refused), *[httpx.ReadError("")] * 3]
    )
    async with WebhookHttpClient() as client:
        assert await verify_action_types.attempt(client, TOKEN, {"type": "nope"}) == (422, refused)
        assert route.call_count == 3
        with pytest.raises(WebhookApiError, match="POST request failed: ReadError"):
            await verify_action_types.attempt(client, TOKEN, {"type": "nope"})
    assert route.call_count == 6


@pytest.mark.asyncio
@respx.mock
async def test_post_is_never_replayed() -> None:
    route = respx.post(f"{WEBHOOK_SITE_API}/token")
    route.side_effect = [httpx.RemoteProtocolError("dropped"), httpx.Response(201, json={"uuid": TOKEN})]
    async with WebhookHttpClient() as client:
        with pytest.raises(WebhookApiError):
            await client.post("/token", json_data={})
    assert route.call_count == 1
