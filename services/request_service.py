"""
Request service for managing webhook requests.

Handles retrieval, search, and deletion of requests
captured by webhook.site endpoints.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any, Callable

import anyio
import httpx

from models.schemas import DeleteFilters, SearchFilters, ToolResult, combine_query
from utils.email_extract import (
    combined_request_text,
    extract_auth_links,
    extract_html_title,
    extract_urls,
    extract_verification_codes,
    normalize_url,
    rank_auth_links,
)
from utils.http_client import (
    PAGE_SIZE_MAX,
    RAW_MAX_BYTES,
    WEBHOOK_SITE_API,
    RawResponse,
    WebhookApiError,
    WebhookHttpClient,
    api_error,
    pagination_summary,
)
from utils.safe_url import (
    HostAllowList,
    PublicOnlyTransport,
    default_ssl_context,
    ensure_public_http_url,
    ensure_public_resolution,
    proxy_for_url,
)
from utils.realtime import SocketFactory, SocketWaiter
from utils.validation import ValidationError, validate_positive_int

# Constants for request handling
DEFAULT_REQUEST_LIMIT = 10
DEFAULT_TIMEOUT_SECONDS = 60
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 120
POLL_INTERVAL_SECONDS = 2.0
SOCKET_POLL_INTERVAL_SECONDS = 10.0
SOCKET_CONNECT_TIMEOUT_SECONDS = 5.0
BODY_PREVIEW_CHARS = 2000
_TRUNCATION_NOTE = "\n...[truncated; use export_webhook_data for the full body]"
_OUTPUT_TRUNCATION_NOTE = "\n...[truncated; use export_webhook_data for all of it]...\n"
FOLLOW_TIMEOUT_SECONDS = 15.0
FOLLOW_MAX_REDIRECTS = 5
FOLLOW_MAX_BYTES = 65536
# rank_auth_links score at which a link is a verify / confirm / magic step, not just a login page.
STRONG_AUTH_LINK_SCORE = 3
RAW_BODY_MAX_BYTES = 262144
EXPORT_MAX_ITEMS = 10000
LATEST_RETRY_SECONDS = 1.5
# The list shows a capture 0.2 to 1.5 s after it was made, and not always in order (seen live).
VISIBLE_WITHIN_SECONDS = 2.0
MAX_LISTEN_SECONDS = 10  # the API's cap on how long a request is held for Set Response
# What Set Response answers in "status". Until late October 2026 it was 3 for delivered and
# 2 for nobody waiting; since then it is 2 and 1 (both seen live). 2 is read the current way.
REPLY_DELIVERED = (2, 3)
REPLY_NOBODY_WAITING = 1
# Token settings a PUT resets when omitted (same list WebhookService merges).
TOKEN_SETTINGS_FOR_PUT = (
    "default_status", "default_content", "default_content_type", "timeout", "cors", "alias",
    "request_limit", "actions", "group_id", "description",
)


def _next_since(data: dict[str, Any], since: int | None) -> int | None:
    """Cursor for the next incremental call: the newest `sorting` seen, else the one passed in.

    With nothing there yet it is 0. Without a cursor the next call would list the newest
    page, and whatever else had arrived by then would never be returned.
    """
    values = [req.get("sorting") for req in data.get("data", []) if isinstance(req.get("sorting"), int)]
    if values:
        return max(values)
    return 0 if since is None and not data.get("total") else since


def _reply_delivered(answer: dict[str, Any]) -> bool | None:
    """Whether a Set Response call reached a waiting caller; None for a status we do not know."""
    status = answer.get("status")
    if status in REPLY_DELIVERED:
        return True
    return False if status == REPLY_NOBODY_WAITING else None


def _event_uuid(event: dict[str, Any]) -> str | None:
    """The captured request a socket event is about ({"request": {"uuid": ...}, "variables": {}})."""
    return event.get("uuid") or (event.get("request") or {}).get("uuid")


def _pagination(data: dict[str, Any], returned: int) -> dict[str, Any]:
    """Pagination summary for a single page of the requests list."""
    return pagination_summary(data, pages_fetched=1, returned=returned, truncated=False)


def _refused(body: str | None) -> bool:
    """Whether the text of an answer is an error of webhook.site itself, or a page of its proxy (seen live).

    Many an API has a text in error.message, so an answer that someone set may as well. "success" tells them apart.
    """
    try:
        answer = json.loads(body or "")
        return answer["success"] is False and isinstance(answer["error"]["message"], str)
    except (ValueError, KeyError, TypeError, RecursionError):
        return any(mark in (body or "") for mark in ("<center>nginx</center>", "Webhook.site</title>"))


def _may_have_arrived(exc: Exception) -> bool:
    """Whether webhook.site may have stored a request although its answer does not say so.

    Its proxy answers 502, or the connection just ends, when the status, a header or the delay set for a URL
    spoils the answer. An answer given through Set Response does not name the request either, and from 400 on
    it looks like an error. The request was stored each time (seen live).
    """
    unusable = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.DecodingError)
    status = getattr(exc, "status_code", None)
    if status is None:
        return isinstance(exc.__cause__, unusable)
    return status in (502, 503, 504) or not _refused(getattr(exc, "response_body", None))


def _proxy_transport(proxy: str) -> httpx.AsyncHTTPTransport:
    """Transport for hops that an operator-configured HTTP(S)_PROXY carries."""
    return httpx.AsyncHTTPTransport(proxy=proxy, verify=default_ssl_context(), trust_env=False)


def preview_body(value: str | None, limit: int = BODY_PREVIEW_CHARS) -> str | None:
    """Return a short preview so list/wait tools do not dump huge bodies."""
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[:limit] + _TRUNCATION_NOTE


def _custom_action_results(req: dict[str, Any]) -> dict[str, Any]:
    """What each custom action printed for a request, by action id, and the ids of the failed ones.

    Long output loses its middle: the last line of a failed action is the reason (seen live).
    """
    results: dict[str, Any] = {}
    output = req.get("custom_action_output")
    if output:  # {action id: [lines]}, but [] when no action ran
        half = BODY_PREVIEW_CHARS // 2
        texts = {action_id: "\n".join(lines) for action_id, lines in output.items()}
        results["custom_action_output"] = {
            action_id: text if len(text) <= BODY_PREVIEW_CHARS else text[:half] + _OUTPUT_TRUNCATION_NOTE + text[-half:]
            for action_id, text in texts.items()
        }
    if req.get("custom_action_errors"):
        results["custom_action_errors"] = req["custom_action_errors"]
    return results


def _csv_row_count(text: str, truncated: bool) -> int:
    """How many requests a CSV export holds; a body in quotes can contain line breaks.

    Of a truncated export only the whole rows count. With one more character at its end the
    last row is always an incomplete one, also when the cut fell exactly between two rows.
    """
    csv.field_size_limit(RAW_MAX_BYTES)  # 128 KB by default, and a body can have more (seen live)
    text = text.replace("\0", "")  # an error before Python 3.11, and webhook.site leaves them in
    if truncated:
        text += "x"
    rows = sum(1 for _ in csv.reader(io.StringIO(text, newline="")))
    return max(rows - (2 if truncated else 1), 0)  # the header is a row too


class RequestService:
    """Service for webhook request operations.
    
    Provides business logic for:
    - Listing all requests
    - Searching requests with filters
    - Getting latest request
    - Deleting individual requests
    - Bulk deleting requests
    """
    
    def __init__(
        self,
        client: WebhookHttpClient,
        follow_allowlist: HostAllowList | None = None,
        socket_factory: SocketFactory | None = None,
    ) -> None:
        """Initialize service with HTTP client.

        Args:
            client: Configured WebhookHttpClient instance
            follow_allowlist: Operator-configured local / internal hosts that
                follow_email_link may open (FOLLOW_EMAIL_LINK_ALLOW_HOSTS)
            socket_factory: Builds the socket.io client used by the wait tools
                (test seam); None uses python-socketio when installed
        """
        self._client = client
        self._follow_allowlist = follow_allowlist or HostAllowList()
        self._socket_factory = socket_factory
    
    async def get_all(
        self,
        webhook_token: str,
        limit: int = DEFAULT_REQUEST_LIMIT,
        request_type: str | None = None,
        page: int = 1,
        since: int | None = None,
    ) -> ToolResult:
        """Get requests sent to a webhook, newest first, one page at a time.

        Args:
            webhook_token: The webhook UUID
            limit: Page size (max 100)
            request_type: Filter by type ('web', 'email', 'dns')
            page: Page number, 1-based
            since: Only requests newer than this `sorting` cursor (see next_since), oldest first

        Returns:
            ToolResult with the requests, a pagination summary and next_since
        """
        # Without `sorting` the API answers oldest first (seen live).
        filters = SearchFilters(request_type=request_type, limit=limit, page=page, since=since)
        data, next_since = await self._list_page(webhook_token, filters)

        requests = [self._format_request(req) for req in data.get("data", [])]

        return ToolResult(
            success=True,
            message=f"Retrieved {len(requests)} requests",
            data={
                "total_requests": len(requests),
                "requests": requests,
                "pagination": _pagination(data, len(requests)),
                "next_since": next_since,
            },
        )
    
    async def search(
        self,
        webhook_token: str,
        filters: SearchFilters,
    ) -> ToolResult:
        """Search requests with query filters.
        
        Args:
            webhook_token: The webhook UUID
            filters: SearchFilters with query, date range, etc.
            
        Returns:
            ToolResult with matching requests
        """
        data, next_since = await self._list_page(webhook_token, filters)

        requests = [self._format_request(req) for req in data.get("data", [])]

        return ToolResult(
            success=True,
            message=f"Found {len(requests)} matching requests",
            data={
                "query": filters.query,
                "total_found": len(requests),
                "requests": requests,
                "pagination": _pagination(data, len(requests)),
                "next_since": next_since,
            },
        )

    async def _list_page(self, webhook_token: str, filters: SearchFilters) -> tuple[dict[str, Any], int | None]:
        """One page of captures with nothing missing below its newest one, and the cursor behind it.

        In a burst the list can show a capture before one that was made earlier. A cursor
        taken at that moment would skip the earlier one for good. So when the newest one is
        that young, wait until everything made before this call can be seen, and list that.
        """
        path = f"/token/{webhook_token}/requests"
        data = await self._client.get(path, params=filters.to_params())
        now = self._client.server_time
        settled = int(((now or 0) - VISIBLE_WITHIN_SECONDS) * 1_000_000)
        if now is not None and (_next_since(data, None) or 0) > settled:
            until = now + 1  # the clock has whole seconds
            await asyncio.sleep(until - now + VISIBLE_WITHIN_SECONDS)
            try:
                data = await self._client.get(path, params=replace(filters, until=int(until * 1_000_000)).to_params())
            except WebhookApiError:
                # Return what there is, and let the next call repeat the youngest rather than skip one.
                return data, max(filters.since or 0, settled)
        return data, _next_since(data, filters.since)

    async def get_request(
        self,
        webhook_token: str,
        request_id: str | None = None,
        raw: bool = False,
    ) -> ToolResult:
        """Get one captured request, the newest one by default.

        Args:
            webhook_token: The webhook UUID
            request_id: A request UUID; None means the latest request
            raw: Also return the untouched body (text, capped) from the /raw endpoint

        Returns:
            ToolResult with the request and what custom actions did for it, or request=None
            when the token exists and is empty
        """
        request_id = request_id or None
        try:
            path = f"/token/{webhook_token}/request/{request_id or 'latest'}"
            data = await self._get_with_latest_retry(path, retry=request_id is None)
        except WebhookApiError as exc:
            if exc.status_code != 404 or request_id is not None:
                raise
            # `latest` answers 404 for an empty URL, for one that does not exist (any more), and
            # after the newest request was deleted, even with older ones left (all seen live).
            # The list tells them apart. For a URL that does not exist it raises the 404 again.
            page = await self._client.get(f"/token/{webhook_token}/requests", params=SearchFilters(limit=1).to_params())
            if not page.get("data"):
                return ToolResult(
                    success=True,
                    message="No requests found for this webhook",
                    data={"request": None},
                )
            data = page["data"][0]

        payload: dict[str, Any] = {"request": {**self._format_request(data), **_custom_action_results(data)}}
        if raw:
            body = await self._raw_body(webhook_token, data["uuid"])  # `latest` may be another request by now
            payload["raw_body"] = body.text
            payload["raw_content_type"] = body.content_type
            payload["raw_truncated"] = body.truncated
        return ToolResult(
            success=True,
            message="Latest request retrieved" if request_id is None else "Request retrieved",
            data=payload,
        )

    async def _get_with_latest_retry(self, path: str, retry: bool) -> dict[str, Any]:
        """GET a request; it can 404 for a moment right after capture, by id and as `latest`."""
        try:
            return await self._client.get(path)
        except WebhookApiError as exc:
            if not retry or exc.status_code != 404:
                raise
            await asyncio.sleep(LATEST_RETRY_SECONDS)
            return await self._client.get(path)

    async def _raw_body(self, webhook_token: str, request_id: str) -> RawResponse:
        """The untouched body of a request. It can 404 for a moment even after the request itself was read (seen live)."""
        path = f"/token/{webhook_token}/request/{request_id}/raw"
        try:
            return await self._client.get_raw(path, accept="*/*", max_bytes=RAW_BODY_MAX_BYTES)
        except WebhookApiError as exc:
            if exc.status_code != 404:
                raise
            await asyncio.sleep(LATEST_RETRY_SECONDS)
            return await self._client.get_raw(path, accept="*/*", max_bytes=RAW_BODY_MAX_BYTES)

    async def update_request(
        self,
        webhook_token: str,
        request_id: str,
        note: str | None = None,
        response_content: str | None = None,
        response_status: int | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> ToolResult:
        """Set a note on a request and/or answer it dynamically (tokens with listen > 0).

        The docs list these under /requests/{id}, but the live API only answers on
        the singular /request/{id} path; the documented path is kept as a fallback.
        """
        outcome: dict[str, Any] = {"request_id": request_id}
        if note is not None:
            note_paths = (
                f"/token/{webhook_token}/request/{request_id}",
                f"/token/{webhook_token}/requests/{request_id}",
            )
            error: WebhookApiError | None = None
            for path in note_paths:
                try:
                    await self._client.put(path, json_data={"note": note})
                    outcome["note"] = note
                    outcome["note_path"] = path
                    error = None
                    break
                except WebhookApiError as exc:
                    # Of two 404 the first says what is missing, the second always 'Token "token" not found' (seen live).
                    if error is None or exc.status_code != 404:
                        error = exc
                    if exc.status_code != 404:
                        break
            if error is not None:
                outcome["note_error"] = str(error)

        if response_content is not None or response_status is not None or response_headers is not None:
            payload: dict[str, Any] = {}
            if response_content is not None:
                payload["content"] = base64.b64encode(response_content.encode("utf-8")).decode("ascii")
            if response_status is not None:
                payload["status"] = response_status
            if response_headers is not None:
                payload["headers"] = response_headers
            result = await self._client.put(
                f"/token/{webhook_token}/request/{request_id}/response",
                json_data=payload,
            )
            delivered = _reply_delivered(result)
            outcome["response_api_status"] = result.get("status")
            outcome["response_delivered"] = delivered
            outcome["response_note"] = {
                True: "Delivered to the waiting caller.",
                False: "Nobody was waiting: a request is only held while the token has listen > 0, and only for "
                "that many seconds. Use respond_to_next_request for that flow.",
                None: "webhook.site answered with an unknown status; check what the caller received.",
            }[delivered]

        failed = "note_error" in outcome
        return ToolResult(
            success=not failed,
            message="Request updated" if not failed else f"Could not set note: {outcome['note_error']}",
            data=outcome,
        )

    async def download_file(
        self,
        webhook_token: str,
        request_id: str,
        file_id: str,
        max_bytes: int = 5_000_000,
    ) -> ToolResult:
        """Download an uploaded file or email attachment as base64."""
        body = await self._client.get_raw(
            f"/token/{webhook_token}/request/{request_id}/download/{file_id}",
            accept="*/*",
            follow_redirects=True,
            max_bytes=max_bytes,
        )
        return ToolResult(
            success=True,
            message=f"Downloaded {len(body.content)} bytes" + (" (truncated)" if body.truncated else ""),
            data={
                "request_id": request_id,
                "file_id": file_id,
                "content_type": body.content_type,
                "size": len(body.content),
                "truncated": body.truncated,
                "content_base64": base64.b64encode(body.content).decode("ascii"),
            },
        )
    
    async def delete_one(
        self,
        webhook_token: str,
        request_id: str,
    ) -> ToolResult:
        """Delete a specific request.
        
        Args:
            webhook_token: The webhook UUID
            request_id: The request UUID to delete
            
        Returns:
            ToolResult indicating success/failure
        """
        status_code = await self._client.delete(
            f"/token/{webhook_token}/request/{request_id}"
        )
        success = status_code in [200, 204]
        
        return ToolResult(
            success=success,
            message="Request deleted successfully" if success else "Failed to delete request",
            data={
                "request_id": request_id,
                "status_code": status_code,
            }
        )
    
    async def delete_all(
        self,
        webhook_token: str,
        filters: DeleteFilters | None = None,
    ) -> ToolResult:
        """Delete all requests, optionally filtered.

        A filtered DELETE answers 200 {"status": true} even when webhook.site could not
        read the filter and removed nothing (seen live: date_to="2026-13-45", or a date
        without a time). The list endpoint rejects the same filter with a 400, so ask it
        first; its total is also how many requests are about to go.

        Args:
            webhook_token: The webhook UUID
            filters: Optional DeleteFilters for type/date range/query

        Returns:
            ToolResult indicating success/failure
        """
        params = filters.to_params() if filters else {}
        matched: int | None = None
        if params:
            try:
                listed = await self._client.get(f"/token/{webhook_token}/requests", params={**params, "per_page": 1})
            except WebhookApiError as exc:
                if exc.status_code != 400:
                    raise
                raise ValidationError(
                    f"webhook.site cannot read this filter, so nothing was deleted: {params}. "
                    "Dates are 'yyyy-MM-dd HH:mm:ss' or expressions like now-7d."
                ) from exc
            matched = listed.get("total")

        status_code = await self._client.delete(
            f"/token/{webhook_token}/request",
            params=params if params else None,
        )
        success = status_code in [200, 204]
        done = f"Deleted requests matching {params}: {matched}" if params else "Requests deleted successfully"

        return ToolResult(
            success=success,
            message=done if success else "Failed to delete requests",
            data={
                "filters_applied": params if params else "none (all requests)",
                **({"matched": matched} if params else {}),
                "status_code": status_code,
            }
        )
    
    @staticmethod
    def _format_request(req: dict[str, Any]) -> dict[str, Any]:
        """Format a raw API request into clean output.
        
        Handles missing or None values gracefully to prevent crashes.
        
        Args:
            req: Raw request data from API
            
        Returns:
            Formatted request dictionary with safe defaults
        """
        content = req.get("content") if req.get("content") is not None else ""
        formatted = {
            "uuid": req.get("uuid", "unknown"),
            "type": req.get("type", "unknown"),
            "method": req.get("method", "UNKNOWN"),
            "content": preview_body(content) or "",
            "text_content": preview_body(req.get("text_content")),
            "headers": req.get("headers", {}),
            "query": req.get("query", {}),
            "url": req.get("url", ""),
            "ip": req.get("ip", "unknown"),
            "created_at": req.get("created_at", "unknown"),
            # Microsecond creation timestamp; pass the largest one back as `since`.
            "sorting": req.get("sorting"),
        }
        if req.get("note"):
            formatted["note"] = preview_body(req["note"])
        if req.get("html_content"):
            formatted["html_omitted"] = True
        attachments = RequestService._attachments(req)
        if attachments:
            formatted["attachments"] = attachments
        return formatted

    @staticmethod
    def _attachments(req: dict[str, Any]) -> list[dict[str, Any]]:
        """Summarise uploaded files / email attachments; download with download_request_file."""
        files = req.get("files") or {}
        entries = files.items() if isinstance(files, dict) else enumerate(files)
        attachments: list[dict[str, Any]] = []
        for field, meta in entries:
            if not isinstance(meta, dict):
                continue
            attachments.append(
                {
                    "field": field,
                    "file_id": meta.get("id"),
                    "filename": meta.get("filename"),
                    "size": meta.get("size"),
                    "content_type": meta.get("content_type"),
                }
            )
        return attachments

    async def wait_for_request(
        self,
        webhook_token: str,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        request_type: str | None = None,
        return_existing: bool = False,
    ) -> ToolResult:
        """Wait for a new request, or optionally return one that already exists.

        Listens on webhook.site's socket when available and polls as a backstop.

        Args:
            webhook_token: The webhook UUID
            timeout_seconds: Maximum time to wait (1-120, default: 60)
            request_type: Filter by type ('web', 'email', 'dns'). None for any.
            return_existing: If True, return a matching existing request immediately.

        Returns:
            ToolResult with the received request or timeout message
        """
        validate_positive_int(
            timeout_seconds,
            "timeout_seconds",
            min_val=MIN_TIMEOUT_SECONDS,
            max_val=MAX_TIMEOUT_SECONDS,
        )

        def found(req: dict[str, Any], waited: bool, source: str) -> ToolResult:
            kind = req.get("type", "unknown")
            message = (
                f"Request received (type: {kind})"
                if waited
                else f"Request found (already received, type: {kind})"
            )
            return ToolResult(
                success=True,
                message=message,
                data={"request": self._format_request(req), "waited": waited, "source": source},
            )

        type_desc = f" of type '{request_type}'" if request_type else ""
        return await self._wait_for_new(
            webhook_token,
            timeout_seconds,
            request_type,
            found,
            return_existing=return_existing,
            per_page=5,
            init_error="Failed to initialize polling",
            timeout_message=f"Timeout: No request{type_desc} received within {timeout_seconds} seconds",
            timeout_data={"timeout": True, "request": None},
        )

    async def _wait_for_new(
        self,
        webhook_token: str,
        timeout_seconds: int,
        request_type: str | None,
        found: Callable[[dict[str, Any], bool, str], ToolResult],
        *,
        return_existing: bool,
        per_page: int,
        init_error: str,
        timeout_message: str,
        timeout_data: dict[str, Any],
    ) -> ToolResult:
        """Shared wait loop: the socket announces, lookups by id read, the list is the backstop.

        The socket names an event before the API can show it. The uuid is kept until the event
        was read, so it is only passed over for being of another type, and a rate limited list
        hides nothing: lookups by id still answer then (seen live). Without a socket the list
        is all there is. The wait never ends without one last look at it.
        """
        # The type goes to the API: among the newest events of any kind, a few DNS
        # lookups (four events each) are enough to hide an email.
        params = SearchFilters(request_type=request_type, limit=per_page).to_params()

        def matches(req: dict[str, Any]) -> bool:
            return not request_type or req.get("type") == request_type

        async def newest(wait_out_limit: bool) -> list[dict[str, Any]]:
            # Sleeping through a rate limit in the middle of a wait would leave the socket unread.
            data = await self._client.get(f"/token/{webhook_token}/requests", params=params, wait_out_limit=wait_out_limit)
            return [req for req in data.get("data", []) if matches(req)]

        oldest = 0  # what was made before this is not new
        limited = 0.0
        try:
            existing = await newest(wait_out_limit=False)
        except WebhookApiError as exc:
            if exc.status_code != 429:
                return ToolResult(success=False, message=f"{init_error}: {exc}", data={"error": str(exc)})
            # What is already there stays unknown until the limit passes. Tell it by its time then.
            existing, limited = [], exc.retry_after or 0.0
            if not return_existing:
                oldest = int((self._client.server_time or time.time()) * 1_000_000)
        if return_existing and existing:
            return found(existing[0], False, "existing")
        seen = {req.get("uuid") for req in existing}
        if len(existing) >= per_page:
            # Older events move up into a full page when newer ones are deleted.
            oldest = min(req.get("sorting") or 0 for req in existing)

        last_poll = time.monotonic() + limited
        deadline = time.monotonic() + timeout_seconds
        interval = POLL_INTERVAL_SECONDS
        announced: dict[str, tuple[float, float]] = {}  # uuid: when to ask for it (again), and the pause after that
        failures = 0
        waiter = SocketWaiter(webhook_token, self._client.api_key, factory=self._socket_factory)

        def end() -> float:
            # What came in time may be readable a little later. Without a socket that can be anything.
            late = announced or waiter.unread or not waiter.connected
            return deadline + (VISIBLE_WITHIN_SECONDS if late else 0)

        try:
            if await waiter.start(timeout=min(SOCKET_CONNECT_TIMEOUT_SECONDS, timeout_seconds)):
                # What came in until now was announced to nobody. The first poll finds it.
                last_poll = max(last_poll, time.monotonic())
            while True:
                if not waiter.connected:
                    interval = POLL_INTERVAL_SECONDS
                pause = max(0.0, min(last_poll + interval, end(), *(at for at, _ in announced.values())) - time.monotonic())
                if waiter.connected or waiter.unread:
                    event = await waiter.next(timeout=pause)
                    uuid = _event_uuid(event) if event else None
                    if uuid and uuid not in seen:
                        announced.setdefault(uuid, (0.0, 0.5))
                else:
                    await asyncio.sleep(pause)

                for uuid, (at, delay) in list(announced.items()):
                    if at > time.monotonic():
                        continue
                    req = await self._announced_request(webhook_token, uuid)
                    if req is None:
                        announced[uuid] = (time.monotonic() + delay, 2 * delay)
                    elif matches(req):
                        return found(req, True, "socket")
                    else:
                        seen.add(uuid)
                        del announced[uuid]

                now = time.monotonic()
                if now < min(last_poll + interval, end()):
                    continue
                last_poll = now
                try:
                    events = await newest(wait_out_limit=now >= end())
                except WebhookApiError as exc:
                    failures += exc.status_code != 429  # a rate limit passes, however long the wait
                    if now >= end() or failures >= 3:
                        return ToolResult(
                            success=False,
                            message=f"API error during polling: {exc}",
                            data={"error": str(exc)},
                        )
                    # Put the next poll off instead of sleeping: the socket still announces events.
                    last_poll = time.monotonic() + (exc.retry_after or 2**failures)
                    interval = POLL_INTERVAL_SECONDS if exc.status_code == 429 else SOCKET_POLL_INTERVAL_SECONDS
                    continue
                for req in events:
                    if req.get("uuid") not in seen and (req.get("sorting") or oldest) >= oldest:
                        return found(req, True, "socket" if req.get("uuid") in announced else "poll")
                existing, failures, interval = events, 0, SOCKET_POLL_INTERVAL_SECONDS
                if now >= end():  # asked again: something may have been announced during that last look
                    break
        finally:
            await waiter.close()

        if existing:
            known = {"request_id": existing[0].get("uuid"), "created_at": existing[0].get("created_at")}
            timeout_message += (
                f". One from {known['created_at']} UTC was already there: call again with return_existing=true to get it"
            )
            timeout_data = {**timeout_data, "already_there": known}
        return ToolResult(success=False, message=timeout_message, data=timeout_data)

    async def _announced_request(self, webhook_token: str, uuid: str) -> dict[str, Any] | None:
        """The event the socket announced, or None while the API cannot show it."""
        try:
            return await self._client.get(f"/token/{webhook_token}/request/{uuid}", wait_out_limit=False)
        except WebhookApiError:
            return None

    def _format_email(self, req: dict[str, Any], extract_links: bool) -> dict[str, Any]:
        """Format a captured email request."""
        email_data: dict[str, Any] = {
            "uuid": req.get("uuid"),
            "from": self._extract_header(req, "from"),
            "sender": req.get("sender"),
            "subject": self._extract_header(req, "subject"),
            "text_content": preview_body(req.get("text_content")),
            "created_at": req.get("created_at"),
        }
        if req.get("checks") is not None:
            email_data["checks"] = req.get("checks")
        if req.get("email_truncated"):
            email_data["email_truncated"] = True
        if req.get("html_content"):
            email_data["html_omitted"] = True
        attachments = self._attachments(req)
        if attachments:
            email_data["attachments"] = attachments
        body = combined_request_text(req)
        email_data["verification_codes"] = extract_verification_codes(body)
        links: list[str] = []
        if extract_links:
            links = extract_urls(body)
            email_data["auth_links"] = extract_auth_links(links, body)
        email_data["all_links"] = links
        return email_data

    async def wait_for_email(
        self,
        webhook_token: str,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        extract_links: bool = True,
        return_existing: bool = False,
    ) -> ToolResult:
        """Wait for a new email, or optionally return one that already exists.

        The email address format is: {token}@emailhook.site

        Args:
            webhook_token: The webhook UUID
            timeout_seconds: Maximum time to wait (1-120, default: 60)
            extract_links: If True, extract all URLs from the email body
            return_existing: If True, return an existing email immediately.

        Returns:
            ToolResult with the email content and extracted links
        """
        validate_positive_int(
            timeout_seconds,
            "timeout_seconds",
            min_val=MIN_TIMEOUT_SECONDS,
            max_val=MAX_TIMEOUT_SECONDS,
        )

        def found(req: dict[str, Any], waited: bool, source: str) -> ToolResult:
            email_data = self._format_email(req, extract_links)
            message = (
                f"Email received: {email_data['subject']}"
                if waited
                else f"Email found (already received): {email_data['subject']}"
            )
            return ToolResult(
                success=True,
                message=message,
                data={"email": email_data, "waited": waited, "source": source},
            )

        return await self._wait_for_new(
            webhook_token,
            timeout_seconds,
            "email",
            found,
            return_existing=return_existing,
            per_page=10,
            init_error="Failed to initialize email polling",
            timeout_message=f"Timeout: No email received within {timeout_seconds} seconds",
            timeout_data={
                "timeout": True,
                "email": None,
                "email_address": f"{webhook_token}@emailhook.site",
            },
        )

    async def follow_email_link(
        self,
        webhook_token: str,
        request_id: str | None = None,
        url: str | None = None,
    ) -> ToolResult:
        """GET a verify / magic / reset link that already arrived in this inbox.

        Args:
            webhook_token: The webhook UUID
            request_id: Open a link from this specific email (the uuid from wait_for_email)
            url: Open this captured link instead of the best-ranked auth link
        """
        wanted = url.strip() if url else None
        request = await self._load_follow_request(webhook_token, request_id, wanted)
        if request is None:
            return ToolResult(
                success=False,
                message="No captured email found. Wait with wait_for_email first.",
            )

        body = combined_request_text(request)
        allowed = extract_urls(body)
        auth_links = extract_auth_links(allowed, body)
        if wanted:
            target = self._match_captured_url(wanted, allowed)
            if target is None:
                raise ValidationError(
                    "That URL was not found in the captured email. Only inbox links can be opened."
                )
        else:
            target = auth_links[0] if auth_links else None
            if not target:
                return ToolResult(
                    success=False,
                    message="No verify / magic / reset link in that email. Pass url= from all_links if you intend to open another captured link.",
                    data={"all_links": allowed, "request_id": request.get("uuid")},
                )

        context = {
            "request_id": request.get("uuid"),
            "opened_url": target,
            "auth_links": auth_links,
        }
        try:
            page = await self._fetch_captured_link(target)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return ToolResult(
                success=False,
                message=f"Failed to open email link: {exc}",
                data=context,
            )
        message = f"Opened email link ({page['status_code']})"
        blocked = page.get("blocked_redirect")
        if blocked:
            message += f"; did not follow the redirect to {blocked['url']}: {blocked['reason']}"
        return ToolResult(
            success=200 <= page["status_code"] < 400,
            message=message,
            data={**context, **page},
        )

    async def respond_to_next_request(
        self,
        webhook_token: str,
        status: int = 200,
        content: str = "",
        headers: dict[str, str] | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        listen_seconds: int = MAX_LISTEN_SECONDS,
    ) -> ToolResult:
        """Hold the next request and answer it with a chosen response, the way whcli forward does.

        Verified live: the API holds an incoming request for the token's `listen`
        seconds, and PUT /request/{id}/response delivers the reply to the waiting
        caller. `listen` is only honoured through PUT, never on POST. Emails and DNS
        lookups are announced as well, but nobody waits for a reply to those.
        """
        validate_positive_int(timeout_seconds, "timeout_seconds", min_val=MIN_TIMEOUT_SECONDS, max_val=MAX_TIMEOUT_SECONDS)
        validate_positive_int(listen_seconds, "listen_seconds", min_val=1, max_val=MAX_LISTEN_SECONDS)
        settings = await self._client.get(f"/token/{webhook_token}")
        previous_listen = int(settings.get("listen") or 0)
        # Nobody waits any more for a reply to what was made before this.
        oldest = int(((self._client.server_time or 0) - previous_listen) * 1_000_000)
        params = SearchFilters(request_type="web", limit=5).to_params()

        async def newest(wait_out_limit: bool = True) -> list[dict[str, Any]]:
            page = await self._client.get(f"/token/{webhook_token}/requests", params=params, wait_out_limit=wait_out_limit)
            return page.get("data", [])

        seen = {req.get("uuid") for req in await newest()}
        waiter = SocketWaiter(webhook_token, self._client.api_key, factory=self._socket_factory)

        async def set_listen(token: dict[str, Any], value: int) -> None:
            merged = {key: token.get(key) for key in TOKEN_SETTINGS_FOR_PUT if token.get(key) is not None}
            await self._client.put(f"/token/{webhook_token}", json_data={**merged, "listen": value})

        async def restore_listen() -> bool:
            try:
                # A PUT replaces all settings, and some may have changed during the wait.
                token = await self._client.get(f"/token/{webhook_token}")
            except WebhookApiError:
                token = settings
            try:
                if int(token.get("listen") or 0) in (previous_listen, listen_seconds):  # else someone set it meanwhile
                    await set_listen(token, previous_listen)
                return True
            except WebhookApiError:
                return False

        async def answer_next() -> ToolResult:
            connected = await waiter.start(timeout=min(SOCKET_CONNECT_TIMEOUT_SECONDS, timeout_seconds))
            deadline = time.monotonic() + timeout_seconds
            unanswered: list[str] = []
            details: dict[str, Any] = {
                "responded_with": {"status": status, "headers": headers or {}, "content": content},
                "listened_via": "socket" if connected else "poll",
            }
            while (remaining := deadline - time.monotonic()) > 0:
                event = None
                on_socket = waiter.connected
                if on_socket:
                    event = await waiter.next(timeout=min(POLL_INTERVAL_SECONDS, remaining))
                else:
                    await asyncio.sleep(min(1.0, remaining))
                request_id = _event_uuid(event) if event else None
                if not request_id:
                    # With a socket too: what came in while it connected was announced to nobody.
                    try:
                        listed = await newest(wait_out_limit=not on_socket)
                    except WebhookApiError:
                        if on_socket:
                            continue
                        raise
                    new = [req["uuid"] for req in listed if req.get("uuid") not in seen and (req.get("sorting") or oldest) >= oldest]
                    request_id = new[-1] if new else None  # the list is newest first
                if not request_id or request_id in seen:
                    continue
                seen.add(request_id)
                answer = await self._client.put(
                    f"/token/{webhook_token}/request/{request_id}/response",
                    json_data={
                        "status": status,
                        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                        "headers": headers or {},
                    },
                )
                delivered = _reply_delivered(answer)
                details["set_response_status"] = answer.get("status")
                if delivered is False:
                    # An email, a DNS lookup, or a caller that has gone. The next request may still come.
                    unanswered.append(request_id)
                    continue
                try:
                    req = await self._get_with_latest_retry(f"/token/{webhook_token}/request/{request_id}", retry=True)
                except WebhookApiError:
                    req = {"uuid": request_id}
                return ToolResult(
                    success=bool(delivered),
                    message=f"Answered the request with {status}"
                    if delivered
                    else "webhook.site answered the reply with an unknown status; check what the caller received",
                    data={"request": self._format_request(req), "answered": delivered, **details},
                )

            for request_id in reversed(unanswered[-20:]):
                req = await self._announced_request(webhook_token, request_id)
                if req and req.get("type") not in ("email", "dns"):
                    message = "Timeout: a request arrived, but its caller was no longer waiting when the reply was set"
                    if listen_seconds < MAX_LISTEN_SECONDS:
                        message += f"; use a longer listen_seconds (max {MAX_LISTEN_SECONDS})"
                    return ToolResult(
                        success=False,
                        message=message,
                        data={"timeout": True, "request": self._format_request(req), "answered": False, **details},
                    )
            return ToolResult(
                success=False,
                message=f"Timeout: no request arrived within {timeout_seconds} seconds",
                data={"timeout": True, "request": None, "listened_via": details["listened_via"]},
            )

        raised = left_on = previous_listen < listen_seconds
        try:
            if raised:
                await set_listen(settings, listen_seconds)
            result = await answer_next()
        except WebhookApiError as exc:
            result = ToolResult(success=False, message=f"API Error: {exc}", data={"error": str(exc)})
        finally:
            # With `listen` left on, every later caller of this URL is kept waiting. The MCP SDK
            # cancels a call through anyio, which would cancel these awaits as well.
            with anyio.move_on_after(20, shield=True):
                await waiter.close()
                left_on = raised and not await restore_listen()
        if left_on:
            result.message += (
                f". The URL still keeps every caller waiting for {listen_seconds} seconds:"
                f" set that back with configure_webhook(listen={previous_listen})"
            )
        return result

    async def _load_follow_request(
        self,
        webhook_token: str,
        request_id: str | None,
        url: str | None = None,
    ) -> dict[str, Any] | None:
        """Pick the email to open a link from.

        Priority: an explicit request_id; else the newest email containing the
        requested url; else the newest email with a strong verify / confirm /
        magic link; else the newest email with any auth link; else the newest
        email.
        """
        if request_id:
            return await self._get_with_latest_retry(f"/token/{webhook_token}/request/{request_id}", retry=True)

        # Emails only: the newest events of any kind can all be web calls.
        data = await self._client.get(
            f"/token/{webhook_token}/requests",
            params=SearchFilters(request_type="email", limit=20).to_params(),
        )
        emails = [req for req in data.get("data", []) if req.get("type") == "email"]
        if not emails:
            return None

        if url:
            for req in emails:
                if self._match_captured_url(url, extract_urls(combined_request_text(req))):
                    return req
            return emails[0]

        scored: list[tuple[int, dict[str, Any]]] = []
        for req in emails:
            body = combined_request_text(req)
            ranked = rank_auth_links(extract_urls(body), body)
            scored.append((ranked[0][0] if ranked else 0, req))
        for threshold in (STRONG_AUTH_LINK_SCORE, 1):
            for score, req in scored:
                if score >= threshold:
                    return req
        return emails[0]

    @staticmethod
    def _match_captured_url(wanted: str, allowed: list[str]) -> str | None:
        """Return the captured form of ``wanted`` (as given, or HTML-unescaped)."""
        for candidate in (wanted, normalize_url(wanted)):
            if candidate in allowed:
                return candidate
        return None

    async def _fetch_captured_link(self, url: str) -> dict[str, Any]:
        """GET a captured link, following at most FOLLOW_MAX_REDIRECTS redirects.

        Direct hops go through PublicOnlyTransport, which resolves each host
        once, rejects private addresses and connects to the vetted IP. When
        HTTP(S)_PROXY applies, the proxy makes the connection, so the target
        is vetted before the request instead. A redirect to a blocked address
        after a successful public hop is reported in ``blocked_redirect``
        rather than failing the call: the request that consumed the token
        already went through.
        """
        current = url
        history: list[dict[str, Any]] = []
        last: dict[str, Any] | None = None
        allowlist = self._follow_allowlist
        headers = {
            "User-Agent": "webhook-mcp-server follow_email_link",
            "Accept": "text/html,text/plain,*/*",
            # No compression: FOLLOW_MAX_BYTES then caps what is read off the wire.
            "Accept-Encoding": "identity",
        }
        clients: dict[str | None, httpx.AsyncClient] = {}

        async with AsyncExitStack() as stack:

            async def client_for(proxy: str | None) -> httpx.AsyncClient:
                if proxy not in clients:
                    transport = (
                        _proxy_transport(proxy) if proxy else PublicOnlyTransport(allowlist=allowlist)
                    )
                    clients[proxy] = await stack.enter_async_context(
                        httpx.AsyncClient(
                            transport=transport,
                            timeout=FOLLOW_TIMEOUT_SECONDS,
                            follow_redirects=False,
                            headers=headers,
                        )
                    )
                return clients[proxy]

            for _ in range(FOLLOW_MAX_REDIRECTS + 1):
                try:
                    ensure_public_http_url(current, allowlist)
                    proxy = proxy_for_url(current)
                    if proxy:
                        await ensure_public_resolution(current, allowlist, timeout=FOLLOW_TIMEOUT_SECONDS)
                    client = await client_for(proxy)
                    async with client.stream("GET", current) as response:
                        location = response.headers.get("location") if response.is_redirect else None
                        if location:
                            last = {"status_code": response.status_code, "final_url": str(response.url)}
                            history.append({"url": current, "status_code": response.status_code})
                            current = str(response.url.join(location))
                            continue
                        raw = await self._read_capped(response)
                        text = raw.decode(response.encoding or "utf-8", errors="replace")
                        return {
                            "status_code": response.status_code,
                            "final_url": str(response.url),
                            "title": extract_html_title(text),
                            "preview": preview_body(text) or "",
                            "redirects": history,
                        }
                except (ValidationError, httpx.InvalidURL) as exc:
                    # httpx raises InvalidURL while preparing the next hop of a
                    # redirect (for example Location: javascript:...).
                    reason = (
                        str(exc)
                        if isinstance(exc, ValidationError)
                        else f"The email link or its redirect target is not a valid http(s) URL: {exc}"
                    )
                    if last is None:
                        if isinstance(exc, ValidationError):
                            raise
                        raise ValidationError(reason) from exc
                    return {
                        **last,
                        "title": None,
                        "preview": "",
                        "redirects": history[:-1],
                        "blocked_redirect": {"url": current, "reason": reason},
                    }

        raise ValidationError(
            f"Too many redirects while opening the email link (gave up after {FOLLOW_MAX_REDIRECTS} at {current})"
        )

    @staticmethod
    async def _read_capped(response: httpx.Response, limit: int = FOLLOW_MAX_BYTES) -> bytes:
        """Read at most ``limit`` bytes of a streamed response body."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            chunks.append(chunk)
            size += len(chunk)
            if size >= limit:
                break
        return b"".join(chunks)[:limit]
    
    async def send_multiple(
        self,
        webhook_token: str,
        payloads: list[dict[str, Any]],
        delay_ms: int = 0,
        headers: dict[str, str] | None = None,
        method: str = "POST",
    ) -> ToolResult:
        """Send one or more requests to a webhook's capture URL.

        Useful for load testing or sending test payloads.

        Args:
            webhook_token: The webhook UUID
            payloads: List of JSON payloads to send
            delay_ms: Delay between requests in milliseconds (default: 0)
            headers: Extra headers for every request
            method: HTTP method (default POST)

        Returns:
            ToolResult with success/failure counts
        """
        results = []
        success_count = 0
        fail_count = 0
        
        for i, payload in enumerate(payloads):
            try:
                response = await self._client.request_raw(
                    method,
                    f"{WEBHOOK_SITE_API}/{webhook_token}",
                    json=payload,
                    headers=headers,
                )
                # A URL that took the request names it, whatever status from 200 on it is set to answer. An unknown
                # URL does not, nor one whose rate_limit action blocked the request, and they answer with 400 or more.
                # An answer given through Set Response does not name the request either (all seen live).
                if "x-request-id" not in response.headers and response.status_code >= 400:
                    error = api_error(method.upper(), f"/{webhook_token}", response)
                    # The answers of a URL with a broken action, "Internal Error" and "Entity not found", do not tell.
                    if _refused(error.response_body) and (response.status_code == 500 or "Entity not found" in str(error)):
                        raise WebhookApiError(
                            f"{error}. A custom action can cause this, such as one with wrong parameters or a provider_id that "
                            "does not exist. manage_custom_actions(action='list') names those it recognises in "
                            "unusable_actions; if there are none, disable the actions one by one"
                        )
                    raise error
                results.append({
                    "index": i,
                    "success": True,
                    "status_code": response.status_code
                })
                success_count += 1
            except Exception as e:
                entry = {"index": i, "success": False, "error": str(e)}
                if _may_have_arrived(e):
                    entry["error"] = (
                        f"{entry['error'].rstrip('.')}. webhook.site may have stored the request all the same: "
                        "look with get_webhook_requests before sending it again"
                    )
                    entry["may_have_arrived"] = True
                results.append(entry)
                fail_count += 1
            
            # Add delay between requests if specified
            if delay_ms > 0 and i < len(payloads) - 1:
                await asyncio.sleep(delay_ms / 1000.0)
        
        errors = [entry["error"] for entry in results if not entry["success"]]
        return ToolResult(
            success=fail_count == 0,
            message=f"Sent {success_count}/{len(payloads)} requests successfully" + (f". {errors[0]}" if errors else ""),
            data={
                "total": len(payloads),
                "success_count": success_count,
                "fail_count": fail_count,
                "results": results
            }
        )
    
    async def export_requests(
        self,
        webhook_token: str,
        limit: int = 100,
        format: str = "json",
        query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        sorting: str = "newest",
        request_type: str | None = None,
    ) -> ToolResult:
        """Export requests with full bodies as JSON (paged) or as the API's CSV file.

        Args:
            webhook_token: The webhook UUID
            limit: Maximum number of requests to export (up to 10000)
            format: 'json' walks the requests list; 'csv' uses /requests/export (paid plans)
            request_type, query, date_from, date_to: Same filters as search_requests
            sorting: 'newest' or 'oldest'

        Returns:
            ToolResult with exported data
        """
        filters: dict[str, Any] = {"sorting": sorting}
        combined = combine_query(request_type, query)
        if combined:
            filters["query"] = combined
        if date_from:
            filters["date_from"] = date_from
        if date_to:
            filters["date_to"] = date_to

        if format == "csv":
            body = await self._client.get_raw(
                f"/token/{webhook_token}/requests/export",
                params={**filters, "per_page": limit},
                accept="text/csv",
            )
            csv_text = body.text
            rows = _csv_row_count(csv_text, body.truncated)
            data = {
                "webhook_token": webhook_token,
                "export_format": "csv",
                "request_count": rows,
                "truncated": body.truncated,
                "csv": csv_text,
            }
            message = f"Exported {rows} requests as CSV"
            if rows >= min(limit, PAGE_SIZE_MAX):  # the limit may have left some out, and only the list tells
                try:
                    page = await self._client.get(f"/token/{webhook_token}/requests", params={**filters, "per_page": 1})
                    data["total"] = page["total"]
                    data["truncated"] = body.truncated or page["total"] > rows
                except WebhookApiError as exc:
                    data["truncated"] = body.truncated or None
                    message += f". Whether there are more is not known: {exc}"
            if ",Array," in csv_text:
                data["custom_action_errors_note"] = "webhook.site writes Array whether an action failed or not; format=json has the ids"
            return ToolResult(success=True, message=message + (" (truncated)" if data["truncated"] else ""), data=data)

        items, pagination = await self._client.paginate(
            f"/token/{webhook_token}/requests",
            {**filters, "per_page": min(limit, PAGE_SIZE_MAX)},
            max_items=limit,
            max_pages=max(1, -(-limit // PAGE_SIZE_MAX)),
        )
        export_data = [
            {
                "uuid": req.get("uuid"),
                "type": req.get("type"),
                "method": req.get("method"),
                "url": req.get("url"),
                "ip": req.get("ip"),
                "hostname": req.get("hostname"),
                "headers": req.get("headers", {}),
                "query": req.get("query", {}),
                "content": req.get("content"),
                "text_content": req.get("text_content"),
                "html_content": req.get("html_content"),
                "sender": req.get("sender"),
                "checks": req.get("checks"),
                "files": req.get("files"),
                "note": req.get("note"),
                "custom_action_output": req.get("custom_action_output"),
                "custom_action_errors": req.get("custom_action_errors"),
                "created_at": req.get("created_at"),
                "user_agent": self._extract_header(req, "User-Agent"),
                "content_type": self._extract_header(req, "Content-Type"),
            }
            for req in items
        ]

        return ToolResult(
            success=True,
            message=f"Exported {len(export_data)} requests",
            data={
                "webhook_token": webhook_token,
                "export_format": "json",
                "request_count": len(export_data),
                "requests": export_data,
                "pagination": pagination,
            },
        )
    
    @staticmethod
    def _extract_header(req: dict[str, Any], header_name: str) -> str:
        """Extract a header value from a request."""
        headers = req.get("headers", {})
        if not headers:
            return "Unknown"
        value = headers.get(header_name, headers.get(header_name.title(), ["Unknown"]))
        if isinstance(value, list):
            return value[0] if value else "Unknown"
        return value or "Unknown"
