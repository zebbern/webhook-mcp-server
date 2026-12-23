"""Replay real recorded exchanges through the real code: same requests sent, same tool results.

The recordings under tests/recordings/live are produced by
``scripts/live_tool_check.py --record tests/recordings/live`` against the live
API. Every HTTP response here was really returned by webhook.site; every
expected tool result was really produced from it, and every request had the
effect the live check verified. Replaying them offline turns that live run into
a regression test of the whole service layer. The requests are compared too:
a mock answers a broken request just as happily as a correct one.

Tools that leave webhook.site (follow_email_link) or depend on the socket
(wait_for_request, wait_for_email) are skipped; their live coverage stays in
the tool check and the live_auth tier.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from models.app_context import AppContext
from services.account_service import AccountService
from services.actions_service import ActionsService
from services.bugbounty_service import BugBountyService
from services.database_service import DatabaseService
from services.request_service import RequestService
from services.schedule_service import ScheduleService
from services.webhook_service import WebhookService
from utils.http_client import WebhookHttpClient

RECORDINGS = Path(__file__).parent / "recordings" / "live"
# Socket-dependent, leave webhook.site, or describe the local environment rather than the API.
SKIP = {"wait_for_request", "wait_for_email", "respond_to_next_request", "follow_email_link", "server_status"}
pytestmark = pytest.mark.skipif(not (RECORDINGS / "tools.json").exists(), reason="no live recordings yet")


def _load() -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    calls = json.loads((RECORDINGS / "tools.json").read_text(encoding="utf-8"))["calls"]
    by_seq: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for line in (RECORDINGS / "http.jsonl").read_text(encoding="utf-8").splitlines():
        entry = json.loads(line) if line.strip() else {}
        if entry.get("kind") == "http":
            by_seq[entry["seq"]].append(entry)
    return calls, by_seq


def _cases() -> list[tuple[str, dict[str, Any], dict[str, Any], list[dict[str, Any]]]]:
    if not (RECORDINGS / "tools.json").exists() or not (RECORDINGS / "http.jsonl").exists():
        return []
    calls, by_seq = _load()
    cases = []
    for call in calls:
        if call["tool"] in SKIP:
            continue
        cases.append((call["tool"], call["args"], call["result"], by_seq.get(call["seq"], [])))
    return cases


def _response(entry: dict[str, Any]) -> httpx.Response:
    headers = dict(entry.get("headers") or {})
    if entry.get("content_type"):
        headers["content-type"] = entry["content_type"]
    if entry["response_is_text"]:
        return httpx.Response(entry["status"], text=entry["response"], headers=headers)
    return httpx.Response(entry["status"], json=entry["response"], headers=headers)


def _sent(request: httpx.Request) -> dict[str, Any]:
    """A request in the form the recorder stores it."""
    try:
        body: Any = json.loads(request.content) if request.content else None
    except ValueError:
        body = request.content.decode("utf-8", errors="replace")
    return _comparable(
        {"method": request.method, "url": str(request.url.copy_with(query=None)), "params": dict(request.url.params), "json": body}
    )


def _comparable(entry: dict[str, Any]) -> dict[str, Any]:
    params = {key: str(value) for key, value in (entry["params"] or {}).items()}
    return {"method": entry["method"], "url": entry["url"], "params": params, "json": entry["json"]}


def _take_date_from(requests: list[dict[str, Any]]) -> dt.datetime:
    """check_for_callbacks looks back from now, the one part of a request that cannot be replayed."""
    value = requests[0]["params"].pop("date_from")
    return dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)


class _Ctx:
    def __init__(self, app: AppContext) -> None:
        self.request_context = type("RC", (), {"lifespan_context": app})()


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the live run waited for is in the recording already."""
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(0))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,expected,exchanges", _cases(), ids=lambda v: v if isinstance(v, str) else "")
async def test_replayed_tool_call_matches_live_result(tool, args, expected, exchanges) -> None:
    import server

    queues: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in exchanges:
        queues[(entry["method"], entry["url"])].append(entry)

    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        for (method, url), entries in queues.items():
            router.route(method=method, url=url).mock(side_effect=[_response(e) for e in entries])
        async with WebhookHttpClient(api_key="recorded") as client:
            app = AppContext(
                client=client,
                webhooks=WebhookService(client),
                requests=RequestService(client),
                bounty=BugBountyService(client),
                account=AccountService(client),
                actions=ActionsService(client),
                schedules=ScheduleService(client),
                databases=DatabaseService(client),
            )
            # Go through the SDK's Tool.run so argument validation and JSON
            # pre-parsing happen exactly as they did for the live client.
            registered = server.mcp._tool_manager.get_tool(tool)  # type: ignore[attr-defined]
            result = await registered.run(args, context=_Ctx(app))
        sent = [_sent(call.request) for call in router.calls]
    recorded = [_comparable(entry) for entry in exchanges]
    if tool == "check_for_callbacks":
        _take_date_from(recorded)
        looked_back = dt.datetime.now(dt.timezone.utc) - _take_date_from(sent)
        assert abs(looked_back - dt.timedelta(minutes=args["since_minutes"])) < dt.timedelta(minutes=1)
    assert sent == recorded
    assert result == expected
