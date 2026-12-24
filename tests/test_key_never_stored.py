"""The API key must never reach a capture URL or a recording.

Background (2026-09-04): send_requests used the API client for the capture URL, so
webhook.site stored the Api-Key header with the captured request and the live
recordings copied it. Two guards now: capture-URL sends use a keyless client, and
the recorder redacts the active key wherever it appears.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from services.request_service import RequestService
from utils import recorder
from utils.http_client import WEBHOOK_SITE_API, WebhookHttpClient

TOKEN = "550e8400-e29b-41d4-a716-446655440000"
KEY = "11111111-2222-4333-8444-555555555555"


@pytest.mark.asyncio
@respx.mock
async def test_capture_url_requests_carry_no_api_key_but_api_calls_do() -> None:
    capture = respx.route(url=f"{WEBHOOK_SITE_API}/{TOKEN}").mock(return_value=httpx.Response(404, text="configured 404", headers={"X-Request-Id": "r1"}))
    api = respx.get(f"{WEBHOOK_SITE_API}/token/{TOKEN}").mock(return_value=httpx.Response(200, json={"uuid": TOKEN}))
    async with WebhookHttpClient(api_key=KEY) as client:
        sent = await RequestService(client).send_multiple(TOKEN, [{"a": 1}, {"b": 2}], method="PUT", headers={"X-Test": "1"})
        await client.get(f"/token/{TOKEN}")
    for call in capture.calls:
        assert "api-key" not in {k.lower() for k in call.request.headers}
    assert capture.calls[0].request.headers["X-Test"] == "1"
    assert api.calls[0].request.headers["Api-Key"] == KEY
    assert sent.success is True and sent.data["results"][1]["status_code"] == 404


@pytest.mark.asyncio
@respx.mock
async def test_the_key_does_not_follow_a_redirect_to_another_host() -> None:
    # Seen live: an attachment download answers 302 to webhook.site's S3 bucket.
    path = f"/token/{TOKEN}/request/r1/download/f1"
    api = respx.get(f"{WEBHOOK_SITE_API}{path}").mock(
        return_value=httpx.Response(302, headers={"location": "https://webhook-email.s3.eu-west-1.amazonaws.com/f1"})
    )
    storage = respx.get("https://webhook-email.s3.eu-west-1.amazonaws.com/f1").mock(return_value=httpx.Response(200, content=b"x"))
    async with WebhookHttpClient(api_key=KEY) as client:
        body = await client.get_raw(path, follow_redirects=True)
    assert body.content == b"x"
    assert api.calls[0].request.headers["Api-Key"] == KEY
    assert "api-key" not in storage.calls[0].request.headers and KEY not in str(storage.calls[0].request.headers.raw)


@pytest.mark.asyncio
@respx.mock
async def test_the_key_stays_on_redirects_within_the_api_but_not_over_plain_http() -> None:
    respx.get(f"{WEBHOOK_SITE_API}/a").mock(return_value=httpx.Response(302, headers={"location": "/b"}))
    same = respx.get(f"{WEBHOOK_SITE_API}/b").mock(return_value=httpx.Response(302, headers={"location": "http://webhook.site/c"}))
    plain = respx.get("http://webhook.site/c").mock(return_value=httpx.Response(200, content=b"x"))
    async with WebhookHttpClient(api_key=KEY) as client:
        await client.get_raw("/a", follow_redirects=True)
    assert same.calls[0].request.headers["Api-Key"] == KEY
    assert "api-key" not in plain.calls[0].request.headers


@pytest.mark.asyncio
@respx.mock
async def test_blanks_and_line_breaks_around_the_key_do_not_count() -> None:
    listing = respx.get(f"{WEBHOOK_SITE_API}/token").mock(return_value=httpx.Response(200, json={"data": []}))
    for given, sent in ((f" {KEY}\r\n", KEY), ("not\u2013ascii", "not\u2013ascii"), (" \n", None), ("", None), (None, None)):
        async with WebhookHttpClient(api_key=given) as client:
            await client.get("/token")
        assert client.api_key == sent and listing.calls.last.request.headers.get("Api-Key") == sent


def test_one_time_links_stay_out_of_the_log() -> None:
    import logging

    import server  # noqa: F401  (configures logging the way the running server does)

    # Not isEnabledFor: that also passes when nothing but the root level hides the lines.
    assert logging.getLogger("httpx").level >= logging.WARNING


def test_recorder_redacts_the_active_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBHOOK_SITE_API_KEY", KEY)
    payload = {"headers": {"api-key": [KEY]}, "text": f"Api-Key: {KEY} and more", "nested": [KEY]}
    clean = recorder.sanitize(payload)
    assert KEY not in str(clean)
    assert clean["headers"]["api-key"] == [recorder.REDACTED_API_KEY]
    assert clean["text"].startswith("Api-Key: 00000000-0000-4000-8000-0000000000ee")


def test_recorder_leaves_values_alone_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEBHOOK_SITE_API_KEY", raising=False)
    assert recorder.sanitize({"k": KEY}) == {"k": KEY}
