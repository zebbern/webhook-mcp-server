"""Record real webhook.site exchanges so offline tests can replay the truth.

Enabled by ``WEBHOOK_MCP_RECORD=<file.jsonl>``. Two kinds of lines are written:

    {"kind": "tool", "seq": 12, "name": "get_webhook_requests"}
    {"kind": "http", "seq": 12, "method": "GET", "url": "...", "params": {...},
     "json": {...}, "status": 200, "content_type": "application/json",
     "response": {...} | "<text>", "response_is_text": false}

``seq`` ties every HTTP exchange to the tool call that caused it, also when calls
overlap, so a replay can select exactly the exchanges of the tool calls it
reproduces.
"""

from __future__ import annotations

import json
import os
import re
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Any

ENV = "WEBHOOK_MCP_RECORD"

# Real mailboxes only: not token inboxes, and not URL userinfo like https://evil.com@webhook.site/...
_EMAIL = re.compile(r"(?<![/\w.])[A-Za-z0-9._%+-]+@(?!email\.webhook\.site|emailhook\.site)[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
REDACTED_API_KEY = "00000000-0000-4000-8000-0000000000ee"
# The tool call this task is running. The SDK runs every call in its own task.
_current_call: ContextVar[int] = ContextVar("recorded_tool_call", default=0)
_IPV4 = re.compile(r"\b(?!127\.|10\.|192\.168\.|0\.0\.0\.0)(?:\d{1,3}\.){3}\d{1,3}\b")


def _fake_email(match: re.Match[str]) -> str:
    """Same-length stand-in, so previews truncated by the tools cut at the same place when replayed."""
    local, domain = match.group(0).rsplit("@", 1)
    fake_local = ("user" + "x" * len(local))[: len(local)]
    fake_domain = ("example" + "x" * max(0, len(domain) - 11) + ".com") if len(domain) >= 11 else "example.com"[: len(domain)]
    return f"{fake_local}@{fake_domain}"


_FAKE_IPS = {7: "1.0.0.1", 8: "10.0.0.1", 9: "10.0.0.10", 10: "10.0.0.100", 11: "203.0.113.1", 12: "203.0.113.10",
             13: "203.0.113.100", 14: "203.10.113.100", 15: "203.100.113.100"}


def _fake_ip(match: re.Match[str]) -> str:
    return _FAKE_IPS.get(len(match.group(0)), "203.0.113.10")


def sanitize(value: Any) -> Any:
    """Replace personal data (emails, public IPs, user names) in recorded payloads."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            is_user_record = "email" in value or "user_type_id" in value
            if key == "name" and isinstance(item, str) and is_user_record:
                out[key] = "Recorded User"
            else:
                out[key] = sanitize(item)
        return out
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        value = _EMAIL.sub(_fake_email, value)
        value = _IPV4.sub(_fake_ip, value)
        api_key = os.environ.get("WEBHOOK_SITE_API_KEY", "").strip()
        if api_key and api_key in value:
            # Belt and braces: the key never belongs in a recording, whatever path it took.
            value = value.replace(api_key, REDACTED_API_KEY)
        return value
    return value


# The account-wide lists, and what each tool result calls its rows.
_ACCOUNT_LISTS = {
    "/token": "webhooks",
    "/groups": "groups",
    "/queues": "queues",
    "/global-variables": "variables",
    "/templates": "templates",
    "/schedules": "schedules",
    "/databases": "databases",
}


def drop_other_objects(exchanges: list[dict[str, Any]], calls: list[dict[str, Any]]) -> None:
    """Take everything the run did not create itself out of a recording, in place.

    Recordings are public. The rest of the account is not: a global variable can hold a
    secret, and a token's UUID is somebody's inbox. The same rows leave the API's lists
    and the tool results, so a replay still matches.
    """
    answers = [e["response"] for e in exchanges if e.get("method") == "POST" and isinstance(e["response"], dict)]
    created = {str(answer[key]) for answer in answers for key in ("uuid", "id") if answer.get(key)}

    def ours(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if str(row.get("uuid") or row.get("token") or row.get("id")) in created]

    for exchange in exchanges:
        if exchange.get("method") != "GET" or exchange["url"].removeprefix("https://webhook.site") not in _ACCOUNT_LISTS:
            continue
        page = exchange["response"]
        if isinstance(page, dict) and page.get("data"):
            kept = ours(page["data"])
            if page.get("total") is not None:
                page["total"] -= len(page["data"]) - len(kept)
            page["data"] = kept
    for call in calls:
        result = call["result"]
        for key in _ACCOUNT_LISTS.values():
            if result.get(key) and "pagination" in result:
                kept = ours(result[key])
                if result["pagination"]["total"] is not None:
                    result["pagination"]["total"] -= len(result[key]) - len(kept)
                result["pagination"]["returned"] = len(kept)
                result["message"] = f"Retrieved {len(kept)} {key}"
                result[key] = kept


class Recorder:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._seq = 0
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text("", encoding="utf-8")

    def mark(self, tool: str) -> None:
        with self._lock:
            self._seq += 1
            _current_call.set(self._seq)
            self._write({"kind": "tool", "seq": self._seq, "name": tool})

    def http(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        json_body: Any,
        status: int,
        content_type: str,
        response: Any,
        response_is_text: bool,
        headers: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            self._write(
                {
                    "kind": "http",
                    "seq": _current_call.get(),
                    "method": method.upper(),
                    "url": url,
                    "params": sanitize(params),
                    "json": sanitize(json_body),
                    "status": status,
                    "content_type": content_type,
                    "headers": headers or {},
                    "response": sanitize(response),
                    "response_is_text": response_is_text,
                }
            )

    def _write(self, line: dict[str, Any]) -> None:
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")


# Response headers that change behaviour and therefore must survive a replay.
REPLAYED_HEADERS = ("location", "retry-after", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")


_recorder: Recorder | None = None
_checked = False


def active() -> Recorder | None:
    """The process-wide recorder, created on first use when the env var is set."""
    global _recorder, _checked
    if not _checked:
        _checked = True
        target = os.environ.get(ENV, "").strip()
        if target:
            _recorder = Recorder(Path(target))
    return _recorder
