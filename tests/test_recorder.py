"""The recorder behind tests/recordings: which call an exchange belongs to, and what is left out."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from utils.recorder import Recorder, drop_other_objects, sanitize

RECORDINGS = Path(__file__).parent / "recordings" / "live"


def _recorded() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    exchanges = [json.loads(line) for line in (RECORDINGS / "http.jsonl").read_text(encoding="utf-8").splitlines()]
    return exchanges, json.loads((RECORDINGS / "tools.json").read_text(encoding="utf-8"))["calls"]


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


def test_a_recording_does_not_say_where_or_on_whose_account_it_was_made() -> None:
    event = {"uuid": "r1", "city": "Springfield", "country": None, "as_number": 3320, "as_name": "Some Telecom", "team_id": 77}
    assert sanitize(event) == {"uuid": "r1", "city": "City", "country": None, "as_number": 64496, "as_name": "Example Network", "team_id": 2002}

    date, stand_in = "2025-05-05T05:05:05.000000Z", "2026-01-01T00:00:00.000000Z"
    user = {"id": 5, "name": "Ann", "user_type_id": 100, "team_id": 77, "last_login_at": date, "two_factor_enabled": 0}
    team = {"id": 77, "subscribed": True, "inactive_at": date, "owner_user_id": 5}
    assert sanitize([user, team]) == [
        {"id": 1001, "name": "Recorded User", "user_type_id": 100, "team_id": 2002, "last_login_at": stand_in, "two_factor_enabled": 1},
        {"id": 2002, "subscribed": True, "inactive_at": stand_in, "owner_user_id": 1001},
    ]
    assert sanitize("https://webhook.site/users/5") == "https://webhook.site/users/1001"
    # What the run made on the account keeps its own id, name and dates. 0 means nobody.
    variable = {"id": 5, "name": "example", "created_at": date, "user_id": 0}
    assert sanitize(variable) == variable


def test_public_addresses_are_replaced_at_their_length() -> None:
    text = "from 198.51.100.7 and [2a02:26f0:1180::17], then 2a02:26f0:1180:21:0:0:5435:1234 at 18:41:49"
    assert sanitize(text) == "from 203.0.113.10 and [2001:db8:1111:1111], then 2001:db8:1111:1111:1111:1111:11 at 18:41:49"
    assert sanitize("10.0.0.7 aa:bb:cc:dd:ee:ff std::map ::1") == "10.0.0.7 aa:bb:cc:dd:ee:ff std::map ::1"


def test_a_recorded_csv_export_hides_the_same_columns() -> None:
    exports = [e["response"] for e in _recorded()[0] if e.get("url", "").endswith("/requests/export") and e["status"] == 200]
    real = exports[0].replace(',Country,ZZ,Region,City,64496,"Example Network",', ',Freedonia,FD,North,Springfield,3320,"The ""Big"", Telecom",')
    real = real.replace(",2002,", ",77,")
    assert real.count("Springfield") > 5
    assert sanitize(real) == exports[0]


def test_the_recordings_hold_nothing_but_stand_ins() -> None:
    exchanges, calls = _recorded()
    assert [e["seq"] for e in exchanges if sanitize(e) != e] == []
    assert [call["seq"] for call in calls if sanitize(call) != call] == []


def test_objects_the_run_did_not_create_are_left_out() -> None:
    exchanges, calls = _recorded()
    listed = next(call for call in calls if call["tool"] == "list_webhooks")
    other, mine = (hook["token"] for hook in listed["result"]["webhooks"])
    # Without the exchange that created it, a URL looks like any other on the account.
    exchanges = [e for e in exchanges if not (e.get("method") == "POST" and e["url"].endswith("/token") and e["response"]["uuid"] == other)]

    drop_other_objects(exchanges, calls)

    pages = [e["response"] for e in exchanges if e.get("method") == "GET" and e["url"] == "https://webhook.site/token" and e["seq"] == listed["seq"]]
    assert [row["uuid"] for page in pages for row in page["data"]] == [mine]
    assert [hook["token"] for hook in listed["result"]["webhooks"]] == [mine]
    assert listed["result"]["message"] == "Retrieved 1 webhooks" and listed["result"]["pagination"]["returned"] == 1


@pytest.mark.parametrize("name", ["global-variables", "groups", "queues", "templates", "schedules", "databases"])
def test_every_account_list_keeps_only_what_the_run_created(name: str) -> None:
    url, key = f"https://webhook.site/{name}", name.removeprefix("global-")
    other, mine = {"id": 1, "name": "other"}, {"id": 2, "name": "mine"}
    page = {"data": [other, mine], "total": 2}
    result = {"message": "", key: copy.deepcopy(page["data"]), "pagination": {"total": 2, "returned": 2}}

    drop_other_objects([{"method": "POST", "url": url, "response": mine}, {"method": "GET", "url": url, "response": page}], [{"result": result}])

    assert page == {"data": [mine], "total": 1}
    assert result[key] == [mine] and result["pagination"] == {"total": 1, "returned": 1}
