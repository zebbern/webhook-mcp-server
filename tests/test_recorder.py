"""The recorder behind tests/recordings: which call an exchange belongs to, and what is left out."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from utils.recorder import REPLAYED_HEADERS, Recorder, drop_other_objects, sanitize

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


def test_the_recordings_keep_the_header_that_says_a_url_took_the_request() -> None:
    """Without it send_requests takes an answer from 400 on for an error, in the replay as well."""
    assert "x-request-id" in REPLAYED_HEADERS
    capture = re.compile(r"https://webhook\.site/[0-9a-f-]{36}")
    sent = [exchange for exchange in _recorded()[0] if exchange["kind"] == "http" and capture.fullmatch(exchange["url"]) and exchange["status"] == 200]
    assert len(sent) > 5 and all(exchange["headers"].get("x-request-id") for exchange in sent)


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
    assert sanitize({"user_type_id": 100, "email": "jörg@bücher.example"})["email"] == "user@examplexxx.com"
    # A setting, not a place.
    assert sanitize({"type": "s3", "parameters": {"region": "eu-west-1"}})["parameters"] == {"region": "eu-west-1"}
    # The variables that a webhook_get_requests action makes of each request (seen live).
    variables = {"req.0.city": None, "req.1.city": "Springfield", "req.1.country": "Freedonia", "req.1.region": "North", "req.1.team_id": 77, "s3.region": "eu"}
    assert sanitize(variables) == {
        "req.0.city": None, "req.1.city": "City", "req.1.country": "Country", "req.1.region": "Region", "req.1.team_id": 2002, "s3.region": "eu",
    }
    # What the run made on the account keeps its own id, name and dates. 0 means nobody.
    variable = {"id": 5, "name": "example", "created_at": date, "user_id": 0}
    assert sanitize(variable) == variable


def test_public_addresses_are_replaced_at_their_length() -> None:
    text = "from 198.51.100.7 and [2a02:26f0:1180::17], then 2a02:26f0:1180:21:0:0:5435:1234 at 18:41:49"
    assert sanitize(text) == "from 203.0.113.10 and [2001:db8:1111:1111], then 2001:db8:1111:1111:1111:1111:11 at 18:41:49"
    assert sanitize("10.0.0.7 aa:bb:cc:dd:ee:ff std::map ::1") == "10.0.0.7 aa:bb:cc:dd:ee:ff std::map ::1"
    # The way mail servers write one, a network, and one with every zero spelled out.
    assert sanitize("[IPv6:2a02:26f0:1180::17]") == "[IPv6:2001:db8:1111:1111]"
    assert sanitize("2a02:26f0::/32") == "2001:db8:11/32"
    assert sanitize("2a02:26f0:1180:0021:0000:0000:5435:1234") == "2001:0db8:1111:1111:1111:1111:1111:1111"


def test_a_recorded_csv_export_hides_the_same_columns() -> None:
    columns = "uuid,type,team_id,ip,country,country_code,region,city,as_number,as_name,hostname,content"
    recorded = next(e["response"] for e in _recorded()[0] if e.get("url", "").endswith("/requests/export") and e["status"] == 200)
    assert set(columns.split(",")) <= set(recorded.split("\n", 1)[0].split(","))
    # webhook.site quotes a field with a space, a quote or a line break in it. A DNS lookup has no place.
    rows = 'r1,web,77,198.51.100.7,Freedonia,FD,"New North",Springfield,3320,"The ""Big"", Telecom",webhook.site,"a, b\nc"\nr2,dns,77,,,,,,,,,'
    assert sanitize(f"{columns}\n{rows}") == (
        f'{columns}\nr1,web,2002,203.0.113.10,Country,ZZ,"Region",City,64496,"Example Network",webhook.site,"a, b\nc"\nr2,dns,2002,,,,,,,,,'
    )


def test_the_recordings_hold_nothing_but_stand_ins() -> None:
    exchanges, calls = _recorded()
    assert [e["seq"] for e in exchanges if sanitize(e) != e] == []
    assert [call["seq"] for call in calls if sanitize(call) != call] == []
    types = json.loads((RECORDINGS.parent / "action_types_live.json").read_text(encoding="utf-8"))["exchanges"]
    assert [exchange["type"] for exchange in types if sanitize(exchange) != exchange] == []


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
    page = {"data": [other, mine], "total": 2, "from": 1, "to": 2, "last_page": 1}
    result = {"message": "", key: copy.deepcopy(page["data"]), "pagination": {"total": 2, "returned": 2}}

    drop_other_objects([{"method": "POST", "url": url, "response": mine}, {"method": "GET", "url": url, "response": page}], [{"result": result}])

    assert page == {"data": [mine], "total": 1, "from": 1, "to": 1, "last_page": 1}
    assert result[key] == [mine] and result["pagination"] == {"total": 1, "returned": 1}


def test_the_number_of_other_urls_is_left_out_too() -> None:
    mine, other = {"uuid": "mine"}, {"uuid": "other"}
    exchanges = [
        {"seq": 1, "method": "GET", "url": "https://webhook.site/token", "response": {"data": [other, other]}},
        {"seq": 2, "method": "POST", "url": "https://webhook.site/token", "response": mine},
        {"seq": 3, "method": "GET", "url": "https://webhook.site/token", "response": {"data": [mine, other]}},
    ]
    calls = [{"seq": seq, "result": {"account": {"tokens_seen": 2}}} for seq in (1, 3)]
    drop_other_objects(exchanges, calls)
    assert [call["result"]["account"]["tokens_seen"] for call in calls] == [0, 1]
