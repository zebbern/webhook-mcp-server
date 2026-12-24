"""Shared pytest configuration."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(autouse=True)
def _no_real_socket(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline tests stay offline: respx stands in for httpx only, so the socket.io client would really connect."""
    if request.node.get_closest_marker("live") or request.node.get_closest_marker("live_auth"):
        return

    def refuse() -> None:
        pytest.fail("this test would connect to ws.webhook.site: pass a socket_factory")

    monkeypatch.setattr("utils.realtime.default_socket_factory", refuse)


@pytest.fixture
def api_key() -> str:
    """The webhook.site API key for ``live_auth`` tests; skips when it is not set."""
    key = os.environ.get("WEBHOOK_SITE_API_KEY", "").strip()
    if not key:
        pytest.skip("WEBHOOK_SITE_API_KEY is not set")
    return key
