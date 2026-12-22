"""The recorder behind tests/recordings: which call an exchange belongs to, and what is left out."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from utils.recorder import Recorder, drop_other_objects

RECORDINGS = Path(__file__).parent / "recordings" / "live"


@pytest.mark.asyncio
async def test_overlapping_calls_keep_their_own_exchanges(tmp_path: Path) -> None:
    log = tmp_path / "http.jsonl"
    recorder = Recorder(log)
    second_started = asyncio.Event()

    def exchange(url: str) -> None:
        recorder.http("GET", url, params=None, json_body=None, status=200, content_type="", response={}, response_is_text=False)

    async def wait_for_email() -> None:
        recorder.mark("wait_for_email")
        await second_started.wait()
        exchange("https://webhook.site/first")

    async def send_requests() -> None:
        recorder.mark("send_requests")
        second_started.set()
        exchange("https://webhook.site/second")

    await asyncio.gather(asyncio.create_task(wait_for_email()), asyncio.create_task(send_requests()))
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    calls = {line["name"]: line["seq"] for line in lines if line["kind"] == "tool"}
    owners = {line["url"].rsplit("/", 1)[1]: line["seq"] for line in lines if line["kind"] == "http"}
    assert owners == {"first": calls["wait_for_email"], "second": calls["send_requests"]}


def test_objects_the_run_did_not_create_are_left_out() -> None:
    exchanges = [json.loads(line) for line in (RECORDINGS / "http.jsonl").read_text(encoding="utf-8").splitlines()]
    calls: list[dict[str, Any]] = json.loads((RECORDINGS / "tools.json").read_text(encoding="utf-8"))["calls"]
    listed = next(call for call in calls if call["tool"] == "list_webhooks")
    other, mine = (hook["token"] for hook in listed["result"]["webhooks"])
    # Without the exchange that created it, a URL looks like any other on the account.
    exchanges = [e for e in exchanges if not (e.get("method") == "POST" and e["url"].endswith("/token") and e["response"]["uuid"] == other)]

    drop_other_objects(exchanges, calls)

    pages = [e["response"] for e in exchanges if e.get("method") == "GET" and e["url"] == "https://webhook.site/token" and e["seq"] == listed["seq"]]
    assert [row["uuid"] for page in pages for row in page["data"]] == [mine]
    assert [hook["token"] for hook in listed["result"]["webhooks"]] == [mine]
    assert listed["result"]["message"] == "Retrieved 1 webhooks" and listed["result"]["pagination"]["returned"] == 1
