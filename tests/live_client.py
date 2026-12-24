"""The client the ``live`` tests share."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from utils.http_client import WebhookApiError, WebhookHttpClient


@asynccontextmanager
async def live_client() -> AsyncIterator[WebhookHttpClient]:
    """Connect to webhook.site, and delete every URL that was created through the client.

    Uses WEBHOOK_SITE_API_KEY when it is set. Without it webhook.site lets an IP address
    create only so many URLs (one a day until it is verified, seen 2026-12-22); a test
    that gets none is skipped with that message.
    """
    key = os.environ.get("WEBHOOK_SITE_API_KEY", "").strip() or None
    created: list[str] = []
    async with WebhookHttpClient(api_key=key) as client:
        send = client.post

        async def post(path: str, *args: Any, **kwargs: Any) -> httpx.Response:
            try:
                response = await send(path, *args, **kwargs)
            except WebhookApiError as exc:
                if path == "/token" and key is None and exc.status_code == 403:
                    pytest.skip(str(exc))
                raise
            if path == "/token":
                created.append(response.json()["uuid"])
            return response

        client.post = post  # type: ignore[method-assign]
        try:
            yield client
        finally:
            for token in created:
                try:
                    await client.delete(f"/token/{token}")
                except WebhookApiError as exc:
                    if exc.status_code != 404:  # 404: the test deleted it itself
                        raise
