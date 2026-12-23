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
# Eight groups, or fewer around or before a "::". A time of day or a MAC address is neither.
_IPV6 = re.compile(
    r"(?:(?<![\w:.])|(?<=\bIPv6:))"
    r"(?:(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?:[0-9a-f]{1,4}:){1,6}(?::[0-9a-f]{1,4}){1,6}|(?:[0-9a-f]{1,4}:){2,7}:)"
    r"(?![\w:])",
    re.IGNORECASE,
)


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


def _fake_ipv6(match: re.Match[str]) -> str:
    length = len(match.group(0))
    return (("2001:0db8" if length == 39 else "2001:db8") + ":1111" * 6)[:length]  # 2001:db8 is for documentation


# Where the recording was made, and whose account it was. Everyone on the team becomes the
# same user, so an id needs no lookup to be the same in a URL, a body and a tool result.
# 64496 is a network number reserved for documentation (RFC 5398).
_STAND_INS: dict[str, Any] = {
    "country": "Country",
    "country_code": "ZZ",
    "region": "Region",
    "city": "City",
    "as_number": 64496,
    "as_name": "Example Network",
    "user_id": 1001,
    "owner_user_id": 1001,
    "team_id": 2002,
    "two_factor_enabled": 1,
}
_USER_PATH = re.compile(r"(?<=/users/)\d+")
_CSV_EXPORT = "uuid,type,"
_CSV_FIELD = re.compile(r'("(?:[^"]|"")*"|[^,"\n]*)(,|\n|$)')


def _sanitize_csv(text: str) -> str:
    """The same columns in a CSV export, field by field, so webhook.site's own quoting stays."""
    columns = text.split("\n", 1)[0].split(",")
    position = 0

    def swap(match: re.Match[str]) -> str:
        nonlocal position
        field, end = match.groups()
        name = columns[position] if position < len(columns) else ""
        position = 0 if end == "\n" else position + 1
        if name in _STAND_INS and field not in ("", name):  # empty, or the header itself
            quote = '"' if field.startswith('"') else ""
            field = f"{quote}{_STAND_INS[name]}{quote}"
        return field + end

    return _CSV_FIELD.sub(swap, text)


def sanitize(value: Any) -> Any:
    """Replace personal data (emails, public IPs, places, the account's users and team) in recorded payloads."""
    if isinstance(value, dict):
        is_user, is_team = "user_type_id" in value, "subscribed" in value
        out: dict[str, Any] = {}
        for key, item in value.items():
            group, dot, field = key.rpartition(".")  # a custom action makes variables such as req.0.city
            if key == "name" and isinstance(item, str) and (is_user or "email" in value):
                out[key] = "Recorded User"
            elif key == "email" and is_user and isinstance(item, str) and "@" in item:
                out[key] = re.sub(".+", _fake_email, item)  # the whole of it: _EMAIL stops at an umlaut
            elif field in _STAND_INS and not isinstance(item, (dict, list)) and (field != "region" or f"{group}{dot}country" in value):
                # The region of an S3 action is a setting, not a place.
                out[key] = _STAND_INS[field] if item or field == "two_factor_enabled" else item
            elif key == "id" and (is_user or is_team):
                out[key] = _STAND_INS["user_id" if is_user else "team_id"]
            elif key.endswith("_at") and item and (is_user or is_team):
                out[key] = "2026-01-01T00:00:00.000000Z"
            else:
                out[key] = sanitize(item)
        return out
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        if value.startswith(_CSV_EXPORT):
            value = _sanitize_csv(value)
        value = _USER_PATH.sub(str(_STAND_INS["user_id"]), value)
        value = _EMAIL.sub(_fake_email, value)
        value = _IPV6.sub(_fake_ipv6, _IPV4.sub(_fake_ip, value))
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

    urls: dict[int, int] = {}  # how many of the account's URLs are left per call
    for exchange in exchanges:
        path = exchange["url"].removeprefix("https://webhook.site") if exchange.get("method") == "GET" else None
        page = exchange.get("response")
        if path not in _ACCOUNT_LISTS or not isinstance(page, dict) or "data" not in page:
            continue
        kept = ours(page["data"])
        if page.get("total") is not None:
            page["total"] -= len(page["data"]) - len(kept)
        if page.get("last_page") == 1:
            page.update({"from": 1 if kept else None, "to": len(kept) or None})
        page["data"] = kept
        if path == "/token":
            urls[exchange["seq"]] = urls.get(exchange["seq"], 0) + len(kept)
    for call in calls:
        result = call["result"]
        if "tokens_seen" in result.get("account", {}):
            result["account"]["tokens_seen"] = urls.get(call["seq"], 0)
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
                    "url": sanitize(url),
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
REPLAYED_HEADERS = ("date", "location", "retry-after", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "x-request-id")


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
