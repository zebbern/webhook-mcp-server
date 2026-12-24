"""
HTTP client utilities for webhook.site API interactions.

Provides a centralized, async HTTP client with proper error handling,
timeout configuration, consistent header management, capped raw downloads
and a pagination helper for the Laravel-style list endpoints.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn

import httpx

from utils import recorder
from utils.logger import setup_logger
from utils.validation import ValidationError

logger = setup_logger(__name__)

# API Configuration
WEBHOOK_SITE_API = "https://webhook.site"
DEFAULT_TIMEOUT = 30.0
CAPTURE_TIMEOUT = 45.0  # a URL can be set to answer after 30 s, plus 10 s for Set Response
DEFAULT_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
}
PAGE_SIZE_MAX = 100
DEFAULT_MAX_PAGES = 20
DEFAULT_MAX_ITEMS = 1000
PAGE_DELAY_SECONDS = 0.3
RAW_MAX_BYTES = 5_000_000
KEEPALIVE_EXPIRY_SECONDS = 4.0
# webhook.site answers 429 with Retry-After (seen: 58 s for the 3/min export
# endpoint). Waits up to this many seconds are absorbed with one retry; longer
# ones surface as an error that names the wait, so a tool call never hangs.
RATE_LIMIT_MAX_WAIT_ENV = "WEBHOOK_MCP_RATE_LIMIT_MAX_WAIT"
RATE_LIMIT_MAX_WAIT_DEFAULT = 15.0
_PATH_PART = re.compile(r"[\w.-]+", re.ASCII)  # ids, aliases and the API's own words
# The connection closed before an answer arrived.
DROPPED_CONNECTION = (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError)


class WebhookApiError(Exception):
    """Custom exception for webhook.site API errors.

    Args:
        message: Error description
        status_code: HTTP status code (if applicable)
        response_body: Raw response body (if available)
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_body: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.retry_after = retry_after


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Seconds the API asked us to wait, from Retry-After (or X-RateLimit-Reset)."""
    header = response.headers.get("retry-after")
    if header and header.strip().isdigit():
        return float(header.strip())
    reset = response.headers.get("x-ratelimit-reset")
    if reset and reset.strip().isdigit():
        import time

        return max(0.0, float(reset) - time.time())
    return None


def _reason(exc: Exception) -> str:
    return str(exc) or type(exc).__name__  # a timeout has no text


def _request_failed(what: str, exc: httpx.RequestError) -> NoReturn:
    """Raise what an API call reports when it got no answer."""
    if isinstance(exc, httpx.LocalProtocolError) and "header" in str(exc):
        # Only the key comes from outside, and httpx quotes it. It must not get into a chat.
        raise ValidationError("WEBHOOK_SITE_API_KEY cannot be sent, it contains a line break or a control character") from None
    raise WebhookApiError(f"{what} failed: {_reason(exc)}") from exc


@dataclass
class RawResponse:
    """A capped, non-JSON response body (CSV export, raw request body, file download)."""

    content: bytes
    content_type: str
    status_code: int
    url: str
    truncated: bool = False

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _text(response: httpx.Response) -> str:
    """The body as text, also when it does not fit the charset that someone set for the answer of a capture URL."""
    try:
        return response.text
    except Exception:  # every codec fails in its own way: "UTF-16 stream does not start with BOM", an empty AssertionError
        return response.content.decode("utf-8", errors="replace")


def _listed(problems: dict[str, Any]) -> str:
    """{field: [messages]} as text. The answer of a capture URL may hold something else in place of the list."""
    return "; ".join(f"{field}: {' '.join(map(str, said)) if isinstance(said, list) else said}" for field, said in problems.items())


def api_error(verb: str, path: str, response: httpx.Response) -> WebhookApiError:
    """Build a WebhookApiError that carries webhook.site's own error text.

    The API answers validation failures with {"error": {"message", "validation": {...}}}
    or {field: [messages]}; surfacing that lets a caller fix the call.
    """
    detail = ""
    text = _text(response)
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or "")
            validation = error.get("validation")
            if isinstance(validation, dict):
                detail += " " + _listed(validation)
        elif isinstance(error, str):
            detail = error
        elif all(isinstance(value, list) for value in body.values()) and body:
            detail = _listed(body)
        elif body.get("message"):
            detail = str(body["message"])
    if not detail:
        detail = text[:200].replace("\n", " ")
    message = f"{verb} {path} failed: {response.status_code}"
    if detail:
        message += f" ({detail.strip()})"
    wait = retry_after_seconds(response) if response.status_code == 429 else None
    if wait is not None:
        message += f". Rate limited: retry after {int(wait)} seconds"
    return WebhookApiError(message, status_code=response.status_code, response_body=text, retry_after=wait)


def _rate_limit_max_wait() -> float:
    import os

    raw = os.environ.get(RATE_LIMIT_MAX_WAIT_ENV, "").strip()
    try:
        return max(0.0, float(raw)) if raw else RATE_LIMIT_MAX_WAIT_DEFAULT
    except ValueError:
        return RATE_LIMIT_MAX_WAIT_DEFAULT


def pagination_summary(page: dict[str, Any], *, pages_fetched: int, returned: int, truncated: bool) -> dict[str, Any]:
    """Normalise the paginator fields webhook.site returns (they differ per endpoint)."""
    last_page = page.get("last_page")
    current_page = page.get("current_page")
    is_last_page = page.get("is_last_page")
    if is_last_page is None:
        if page.get("next_page_url") is not None:
            is_last_page = False
        elif last_page is not None and current_page is not None:
            is_last_page = current_page >= last_page
        elif "next_page_url" in page:
            is_last_page = True
    return {
        "total": page.get("total"),
        "per_page": page.get("per_page"),
        "current_page": current_page,
        "last_page": last_page,
        "is_last_page": is_last_page,
        "pages_fetched": pages_fetched,
        "returned": returned,
        "truncated": truncated,
    }


class WebhookHttpClient:
    """Async HTTP client for webhook.site API.

    Provides methods for common HTTP operations with consistent
    error handling and configuration.

    Usage:
        async with WebhookHttpClient() as client:
            response = await client.get("/token/abc123")
    """

    def __init__(
        self,
        base_url: str = WEBHOOK_SITE_API,
        timeout: float = DEFAULT_TIMEOUT,
        api_key: str | None = None,
    ) -> None:
        """Initialize the HTTP client.

        Args:
            base_url: Base URL for API requests
            timeout: Request timeout in seconds
            api_key: Optional API key for authenticated requests
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.api_key = (api_key or "").strip() or None  # one read from a file often ends in a line break
        self._client: httpx.AsyncClient | None = None
        self._capture_client: httpx.AsyncClient | None = None
        self.rate_limit_max_wait = _rate_limit_max_wait()
        # webhook.site's clock when it last answered, in Unix time and whole seconds. The same
        # clock as `sorting` and `created_at` (checked live); the local one may be off.
        self.server_time: float | None = None

    async def __aenter__(self) -> WebhookHttpClient:
        """Enter async context manager."""
        headers = DEFAULT_HEADERS.copy()
        if self.api_key:
            headers["Api-Key"] = self.api_key.encode()  # as text httpx takes ASCII only

        recording = [self._record_response] if recorder.active() is not None else []
        # webhook.site drops idle keep-alive connections after a few seconds
        # ("Server disconnected without sending a response" when a pooled
        # connection is reused after a 5 s pause, seen live). Expire ours first.
        limits = httpx.Limits(keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS)
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            headers=headers,
            event_hooks={"request": [self._keep_key_home], "response": [self._note_time, *recording]},
            limits=limits,
        )
        # Requests to a token's capture URL are stored by webhook.site, headers
        # included, so they must never carry the Api-Key header (it ended up in
        # the request history and in the recordings once). Separate client, no key.
        self._capture_client = httpx.AsyncClient(
            timeout=max(self.timeout, CAPTURE_TIMEOUT),
            headers=DEFAULT_HEADERS.copy(),
            event_hooks={"response": recording},
            limits=limits,
        )
        return self

    async def _keep_key_home(self, request: httpx.Request) -> None:
        """Drop the key from a request that leaves the API's origin.

        httpx runs this for every redirect hop and itself only strips Authorization
        there. Attachment downloads redirect to Amazon S3, which was sent the key.
        """
        home = httpx.URL(self.base_url)
        if (request.url.scheme, request.url.host, request.url.port) != (home.scheme, home.host, home.port):
            request.headers.pop("Api-Key", None)

    async def _note_time(self, response: httpx.Response) -> None:
        try:
            self.server_time = parsedate_to_datetime(response.headers["date"]).timestamp()
        except (KeyError, ValueError):
            pass

    @staticmethod
    async def _record_response(response: httpx.Response) -> None:
        """Log the exchange for tests/recordings when WEBHOOK_MCP_RECORD is set."""
        active = recorder.active()
        if active is None:
            return
        await response.aread()
        request = response.request
        content_type = response.headers.get("content-type", "")
        try:
            body: Any = response.json()
            is_text = False
        except ValueError:
            body = _text(response)
            is_text = True
        try:
            await request.aread()  # streamed requests have not buffered their body yet
            raw = request.content
        except Exception:
            raw = b""
        try:
            sent: Any = json.loads(raw) if raw else None
        except ValueError:
            sent = raw.decode("utf-8", errors="replace")
        active.http(
            request.method,
            str(request.url.copy_with(query=None)),
            params=dict(request.url.params) or None,
            json_body=sent,
            status=response.status_code,
            content_type=content_type,
            response=body,
            response_is_text=is_text,
            headers={name: response.headers[name] for name in recorder.REPLAYED_HEADERS if name in response.headers},
        )

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Exit async context manager."""
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._capture_client:
            await self._capture_client.aclose()
            self._capture_client = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Get the underlying httpx client."""
        if self._client is None:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")
        return self._client

    def _build_url(self, path: str) -> str:
        """Build full URL from path."""
        path = path.lstrip("/")
        for part in path.split("/"):
            # DELETE /token/{token}/request/ without the id deletes every request (seen live). That is
            # also what is left of "#3" and "?" on the way, and ".." deletes the URL itself.
            if not _PATH_PART.fullmatch(part) or not part.strip("."):
                raise ValidationError(f"{part!r} is not a valid id, nothing was sent")
        return f"{self.base_url}/{path}"

    @staticmethod
    def _accept(accept: str | None) -> dict[str, str] | None:
        return {"Accept": accept} if accept else None

    async def _send(self, method: str, url: str, *, wait_out_limit: bool = True, **kwargs: Any) -> httpx.Response:
        """Send a request; on a short 429 wait as told and retry once (unless told not to).

        Idempotent calls (GET, HEAD, PUT, DELETE) are also retried once when the
        connection drops before a response arrives ("Server disconnected without
        sending a response" happened once in 108 live calls). POST is never
        replayed: it could create a second token or action.
        """
        try:
            response = await self.client.request(method, url, **kwargs)
        except DROPPED_CONNECTION as exc:
            if method.upper() not in ("GET", "HEAD", "PUT", "DELETE"):
                raise
            logger.warning("Transient %s on %s %s, retrying once", type(exc).__name__, method, url)
            await asyncio.sleep(0.5)
            response = await self.client.request(method, url, **kwargs)
        if response.status_code == 429 and wait_out_limit:
            wait = retry_after_seconds(response)
            if wait is not None and wait <= self.rate_limit_max_wait:
                await asyncio.sleep(wait + 0.5)
                response = await self.client.request(method, url, **kwargs)
        return response

    async def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        accept: str | None = None,
        wait_out_limit: bool = True,
    ) -> dict[str, Any]:
        """Perform GET request.

        Args:
            path: API path (e.g., "/token/abc123")
            params: Query parameters
            accept: Override the Accept header for this call
            wait_out_limit: Sleep through a short rate limit and try again, instead of raising

        Returns:
            Parsed JSON response

        Raises:
            WebhookApiError: On HTTP or API errors
        """
        try:
            response = await self._send(
                "GET",
                self._build_url(path),
                wait_out_limit=wait_out_limit,
                params=params,
                headers=self._accept(accept),
            )
            response.raise_for_status()
            try:
                return response.json()
            except ValueError as e:
                raise WebhookApiError(f"GET {path} was not answered with JSON") from e
        except httpx.HTTPStatusError as e:
            raise api_error("GET", path, e.response) from e
        except httpx.RequestError as e:
            _request_failed("Request", e)

    async def get_raw(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        accept: str | None = None,
        follow_redirects: bool = False,
        max_bytes: int = RAW_MAX_BYTES,
    ) -> RawResponse:
        """GET a non-JSON body (CSV, raw request content, file download), capped at max_bytes."""
        try:
            return await self._get_raw_once(path, params, accept, follow_redirects, max_bytes)
        except WebhookApiError as exc:
            # Same second chance as _send: a short rate limit or a dropped connection.
            if exc.status_code == 429 and exc.retry_after is not None and exc.retry_after <= self.rate_limit_max_wait:
                await asyncio.sleep(exc.retry_after + 0.5)
            elif isinstance(exc.__cause__, DROPPED_CONNECTION):
                await asyncio.sleep(0.5)
            else:
                raise
        return await self._get_raw_once(path, params, accept, follow_redirects, max_bytes)

    async def _get_raw_once(
        self,
        path: str,
        params: dict[str, Any] | None,
        accept: str | None,
        follow_redirects: bool,
        max_bytes: int,
    ) -> RawResponse:
        try:
            async with self.client.stream(
                "GET",
                self._build_url(path),
                params=params,
                headers=self._accept(accept),
                follow_redirects=follow_redirects,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()  # keep the error body for the message
                response.raise_for_status()
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > max_bytes:  # with exactly max_bytes there may be more to come
                        break
                return RawResponse(
                    content=b"".join(chunks)[:max_bytes],
                    content_type=response.headers.get("content-type", ""),
                    status_code=response.status_code,
                    url=str(response.url),
                    truncated=size > max_bytes,
                )
        except httpx.HTTPStatusError as e:
            raise api_error("GET", path, e.response) from e
        except httpx.RequestError as e:
            _request_failed("Request", e)

    async def paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_items: int = DEFAULT_MAX_ITEMS,
        delay: float = PAGE_DELAY_SECONDS,
        accept: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Walk a paginated list endpoint and return (items, pagination summary).

        Stops on the endpoint's own last-page signal, or when max_items / max_pages
        is reached (then ``truncated`` is True). Sleeps ``delay`` between pages to
        stay inside webhook.site rate limits.
        """
        query = dict(params or {})
        query.setdefault("page", 1)
        items: list[dict[str, Any]] = []
        page: dict[str, Any] = {}
        pages_fetched = 0
        truncated = False
        while True:
            page = await self.get(path, params=query, accept=accept)
            pages_fetched += 1
            data = page.get("data") or []
            items.extend(data)
            summary = pagination_summary(page, pages_fetched=pages_fetched, returned=len(items), truncated=False)
            if not data or summary["is_last_page"] is not False:
                break
            if len(items) >= max_items or pages_fetched >= max_pages:
                truncated = True
                break
            query["page"] = int(query["page"]) + 1
            if delay:
                await asyncio.sleep(delay)
        if len(items) > max_items:
            items = items[:max_items]
            truncated = True
        return items, pagination_summary(page, pages_fetched=pages_fetched, returned=len(items), truncated=truncated)

    async def post(
        self,
        path: str,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        allow_redirect: bool = False,
    ) -> httpx.Response:
        """Perform POST request.

        Args:
            path: API path
            json_data: JSON body data
            headers: Additional headers
            params: Query parameters
            allow_redirect: Treat a 3xx answer as success (some web routes redirect)

        Returns:
            Full httpx Response object

        Raises:
            WebhookApiError: On HTTP or API errors
        """
        try:
            response = await self._send(
                "POST",
                self._build_url(path),
                json=json_data,
                headers=headers,
                params=params,
            )
            if allow_redirect and response.is_redirect:
                return response
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as e:
            raise api_error("POST", path, e.response) from e
        except httpx.RequestError as e:
            _request_failed("POST request", e)

    async def put(
        self,
        path: str,
        json_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform PUT request.

        Args:
            path: API path
            json_data: JSON body data

        Returns:
            Parsed JSON response (empty dict when the body is not JSON)

        Raises:
            WebhookApiError: On HTTP or API errors
        """
        try:
            response = await self._send(
                "PUT",
                self._build_url(path),
                json=json_data,
            )
            response.raise_for_status()
            try:
                return response.json()
            except ValueError:
                return {}
        except httpx.HTTPStatusError as e:
            raise api_error("PUT", path, e.response) from e
        except httpx.RequestError as e:
            _request_failed("PUT request", e)

    async def delete(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> int:
        """Perform DELETE request.

        Args:
            path: API path
            params: Query parameters

        Returns:
            HTTP status code

        Raises:
            WebhookApiError: On HTTP or API errors
        """
        try:
            response = await self._send(
                "DELETE",
                self._build_url(path),
                params=params,
            )
            response.raise_for_status()
            return response.status_code
        except httpx.HTTPStatusError as e:
            raise api_error("DELETE", path, e.response) from e
        except httpx.RequestError as e:
            _request_failed("DELETE request", e)

    async def request_raw(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send any HTTP method to an absolute URL, such as the capture URL of a token.

        The response is returned as-is (no raise_for_status): the token's configured
        status code is part of what the caller wants to see.

        Raises:
            WebhookApiError: On connection errors
        """
        if self._capture_client is None:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")
        try:
            return await self._capture_client.request(
                method.upper(),
                url,
                json=json,
                headers=headers,
            )
        except httpx.RequestError as e:
            raise WebhookApiError(f"{method.upper()} request failed: {_reason(e)}") from e
