"""The action-type reference is real data: generated from the docs and annotated by a live run."""

from __future__ import annotations

import datetime as dt
import functools
import json
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils import action_types
from utils.validation import ValidationError

TOKEN = "550e8400-e29b-41d4-a716-446655440000"


def test_reference_covers_every_type_with_a_live_verdict() -> None:
    data = action_types.load()
    types = data["types"]
    assert len(types) >= 63
    assert dt.date.fromisoformat(data["verified_at"]) <= dt.date.today()
    for name, entry in types.items():
        assert entry["verified"]["status"] in action_types.STATUS_TEXT, name
        assert entry["verified"]["checked_at"] == data["verified_at"], name
    assert "mock" in types and "validate_json" in types  # exist live, absent from the API list
    assert sum(1 for e in types.values() if e["verified"]["status"] == "ok") >= 29


def test_live_required_params_are_marked() -> None:
    condition = action_types.describe("condition")
    assert condition["params"]["value"]["required"] is True
    assert "500" in condition["params"]["value"]["live_note"]
    assert condition["params"]["input"]["required"] is True
    assert action_types.required_params(action_types.all_types()["text_map"]) == ["source", "operator", "variable_name", "default", "mappings"]


def test_types_that_run_through_a_provider_say_so() -> None:
    """Live, 2026-12-23: a URL with an sftp action without `provider_id`, optional in the docs, answers with a 500."""
    for name in ("sftp_download", "sftp_upload", "ssh_run_command"):
        assert action_types.describe(name)["verified"]["status"] == "needs_provider"
        with pytest.raises(ValidationError, match="needs parameters: provider_id"):
            action_types.validate_action(name, {"host": "h", "username": "u", "path": "/", "content": "c", "command": "ls"})
        assert "needs provider_id to be set" in (action_types.unusable(name, {"host": "h"}) or "")  # a saved one
    with pytest.raises(ValidationError, match='provider_id ."password" to log in with username and password'):
        action_types.validate_action("sftp_upload", {"host": "h", "username": "u", "path": "/", "content": "c"})
    action_types.validate_action("sftp_upload", {"provider_id": "password", "host": "h", "username": "u", "password": "p", "path": "/", "content": "c"})
    for name, entry in action_types.all_types().items():
        assert entry["verified"]["status"] == "needs_provider" or not entry["params"].get("provider_id"), name


@pytest.mark.parametrize(
    ("status", "body", "verdict"),
    [
        (200, {"success": True, "result": {"output": {"a": ["JSON is valid."]}}}, "ok"),
        (200, {"success": True, "result": {"output": {"a": ["Could not send email: Message body empty"]}}}, "runtime_error"),
        (200, {"success": True, "result": {"output": {"a": ['Dropbox: Could not get file "/a": No query results for model [App\\Models\\Provider] 1']}}}, "needs_provider"),
        (404, {"success": False, "error": {"message": "Entity not found", "ids": ["1"]}}, "needs_provider"),
    ],
)
def test_the_live_run_calls_a_type_ok_only_when_it_worked(status: int, body: dict, verdict: str) -> None:
    """Answers of 2026-12-23. The middle two were called ok, which the reference shows as "verified working"."""
    from scripts.verify_action_types import classify

    assert classify(status, body, {"parameters": {"provider_id": "1"}})[0] == verdict


def test_describe_and_summarise_shapes() -> None:
    http = action_types.describe("http")
    assert http["params"]["url"]["required"] is True
    assert http["params"]["mode"]["in"] == ["text", "json", "multipart", "urlencoded", "forward"]
    assert http["verified"]["status"] == "ok"
    assert http["example_parameters"]["url"].startswith("https://example.com")
    provider = action_types.describe("aws_s3_put_object")
    assert provider["verified"]["status"] == "needs_provider" and "provider" in provider["note"].lower()
    summary = action_types.summarise("send_email", action_types.all_types()["send_email"])
    assert summary["required"] == ["recipient", "subject"] and "sender" in summary["optional"]


def test_validate_action_rejects_missing_parameters() -> None:
    with pytest.raises(ValidationError, match="needs parameters: url"):
        action_types.validate_action("http", {})
    with pytest.raises(ValidationError, match="input, value"):
        action_types.validate_action("condition", {"operator": "eq", "action": "stop"})
    action_types.validate_action("condition", {"input": "$request.type$", "operator": "eq", "value": "web", "action": "stop"})


ROW = {"input": "a", "operator": "eq", "value": "a"}
CONDITIONS = {"conditions": [ROW], "mode": "all", "action": "noop"}
HTTP = {"url": "https://example.com/", "method": "POST"}
MAP = {"source": "a", "operator": "eq", "variable_name": "m", "default": "x", "mappings": [{"from": "a", "to": "b"}]}
RANDOM = {"name": "v", "mode": "random_number"}


@pytest.mark.parametrize(
    ("name", "parameters", "why"),
    [
        # The URL answered every request with a 500 and stored none of them.
        ("http", {**HTTP, "headers": {"X-A": "1"}}, "headers as text .One 'Name: value' per line"),
        ("http", {**HTTP, "content": {"a": 1}}, "content as text"),
        ("http", {**HTTP, "auth": {"mode": "basic", "username": ["u"]}}, "auth.username as text"),
        ("http", {**HTTP, "mode": "multipart", "multipart": {"a": "b"}}, "multipart as a list of objects"),
        ("http", {**HTTP, "retry": {"enabled": True, "retries": "two"}}, "retry.retries as a number"),
        ("modify_response", {"headers": ["X-A: 1"]}, "headers as text"),
        ("conditions", {**CONDITIONS, "conditions": [ROW, {"input": "$a$", "operator": "ex"}]}, r"conditions.\*.value in every row"),
        ("conditions", {**CONDITIONS, "conditions": [{**ROW, "value": ["a"]}]}, r"conditions.\*.value as text"),
        ("conditions", {**CONDITIONS, "conditions": json.dumps([ROW])}, "conditions as a list of objects"),
        ("conditions", {**CONDITIONS, "conditions": ROW}, "conditions as a list of objects"),
        ("text_map", {**MAP, "mappings": [{"to": "b"}]}, r"mappings.\*.from in every row"),
        ("text_map", {**MAP, "mappings": {"a": "b"}}, "mappings as a list of objects"),
        ("rate_limit", {"period": "1m", "count": 5}, "period as a number"),
        ("rate_limit", {"period": "$n$", "count": 5}, "period as a number"),
        ("webhook_get_requests", {"token_id": TOKEN, "max": "$n$"}, "max as a number .A .variable. is not replaced here"),
        ("http", {**HTTP, "retry": {"enabled": True, "retries": 1, "delay": "$n$"}}, "retry.delay as a number"),
        ("set_variable", RANDOM, "from and to"),
        ("set_variable", {**RANDOM, "random_number": {"from": 5, "to": 3}}, "from and to, the lower one first"),
        ("set_variable", {**RANDOM, "random_number": [{"from": 1, "to": 2}]}, "random_number as an object"),
        ("set_variable", {"name": "v", "mode": "random", "random": {"length": "five"}}, "random.length as a number"),
        # It was passed over, or the action failed each time.
        ("set_variable", {"name": "v", "mode": "random", "random": [{"length": 5}]}, "random as an object"),
        ("set_variable", {"name": "v", "mode": "date", "date": {"format": "Y/m/d"}}, "date.format to be one of iso8601, .*, user, not 'Y/m/d'"),
        ("rate_limit", {"period": 60, "count": "many"}, "count as a number"),
        ("http", {**HTTP, "auth": "user:password"}, "auth as an object"),
        ("http", {**HTTP, "retry": True}, "retry as an object"),
        ("http", {**HTTP, "timeout": {"seconds": 5}}, "timeout as a number"),
        ("send_email", {"recipient": ["a@example.com"], "subject": "s"}, "recipient as text"),
        ("send_email", {"recipient": "a@example.com", "subject": "s", "attachments": "report.txt"}, "attachments as a list"),
        ("google_sheets_add_row", {"provider_id": "p", "spreadsheet_id": "s", "range": "A1", "values": ["a"]}, "values as text"),
        ("http", {**HTTP, "mode": "multipart", "multipart": [{"name": "a"}]}, r"multipart.\*.content in every row"),
        ("text_replace", {"source": "a", "variable_name": "m", "replacements": [{"from": "a"}]}, r"replacements.\*.to in every row"),
        ("pdf_generate", {"content": "x", "mode": "nope"}, "mode to be one of html, markdown, not 'nope'"),
        ("validate_json", {"source": "{}", "schema": "nope"}, "schema as JSON or a URL"),
        ("validate_json", {"source": "{}", "schema": '{"type": "object",}'}, "schema as JSON or a URL"),
        ("validate_json", {"source": "{}", "schema": "null"}, "schema as JSON or a URL"),
        ("http", {**HTTP, "mode": "multipart", "multipart": ""}, "multipart as a list of objects"),
        ("set_variable", {"name": "v", "mode": "date", "date": ""}, "date as an object"),  # not tried live, "now" was
        ("http", {**HTTP, "mode": "json", "multipart": "a=1"}, "multipart as a list of objects"),  # not tried live, mode text was
        # An unknown operator breaks the condition or never matches, like a regex without delimiters. An unknown action never
        # stops, with an unknown mode only the last row counts.
        ("condition", {**ROW, "operator": "ex", "action": "stop"}, "operator to be one of eq, .*, lte, not 'ex'. Type 'conditions' knows it"),
        ("condition", {**ROW, "operator": "equals", "action": "stop"}, "operator to be one of eq, .*, lte, not 'equals'$"),
        ("condition", {**ROW, "action": "halt"}, "action to be one of stop, continue, noop, not 'halt'"),
        ("condition", {**ROW, "action": "true"}, "not 'true'$"),
        ("conditions", {**CONDITIONS, "conditions": [ROW, {**ROW, "operator": "equals"}]}, "not 'equals'"),
        ("conditions", {**CONDITIONS, "conditions": [ROW, {**ROW, "operator": "regex", "value": "web|dns"}]}, r"breaks: PHP cannot read the regex 'web\|dns': it needs delimiters"),
        ("conditions", {**CONDITIONS, "mode": "any"}, "mode to be one of one, all, none, not 'any' .one: at least one matches"),
        ("text_map", {**MAP, "operator": "ex"}, "not 'ex' .Compared against each mapping"),
        # The caller got a 502 or a closed connection. The request was stored.
        ("modify_response", {"content": "c", "status": "101", "headers": ""}, "breaks: no answer can have the status 101"),
        ("modify_response", {"content": "c", "status": 103}, "the status 103"),
        ("modify_response", {"headers": "X-A: 1\nContent Type: text/html"}, "the header 'Content Type: text/html' has a blank in its name"),
        ("modify_response", {"headers": ": x"}, "the header ': x' has no name"),
        ("modify_response", {"headers": '{"X-A": "1", "Content Type": "text/html"}'}, "the header 'Content Type: text/html' has a blank in its name"),  # as JSON not tried live
    ],
)
def test_parameters_that_webhook_site_saves_but_cannot_use_are_refused(name: str, parameters: dict, why: str) -> None:
    """Live, 2026-12-23: the API answered 201 to each of these."""
    with pytest.raises(ValidationError, match=why):
        action_types.validate_action(name, parameters)


@pytest.mark.parametrize(
    ("name", "parameters"),
    [
        ("http", {**HTTP, "mode": "text", "multipart": [{"name": "", "content": ""}], "urlencoded": [{"name": "", "value": ""}], "auth": {"mode": None}, "timeout": None}),
        ("http", {**HTTP, "content": 5, "multipart": [], "urlencoded": [], "auth": [], "retry": []}),
        ("set_variable", {"name": "v", "mode": "text", "random": {"length": 16, "characters": [], "alphabet": ""}, "random_number": {"from": None, "to": None}, "date": {"format": "iso8601"}}),
        ("http", {**HTTP, "retry": False}),
        ("http", {**HTTP, "auth": "", "retry": ""}),
        ("validate_json", {"source": "{}", "schema": '{"type": "object"}'}),
        ("validate_json", {"source": "{}", "schema": "$request.content$"}),
        # Settings that do not count: for another mode, or for a retry that is off.
        ("http", {**HTTP, "mode": "json", "content": "{}", "multipart": "", "urlencoded": False}),
        ("set_variable", {"name": "v", "mode": "text", "value": "x", "random": "", "random_number": False, "date": ""}),
        ("http", {**HTTP, "mode": "text", "retry": {"enabled": False, "retries": "two", "delay": "x"}}),
        ("set_variable", {"name": "v", "mode": "text", "random": {"length": "five"}}),
        ("set_variable", {"name": "v", "mode": "date", "date": {"format": ""}}),
        ("set_variable", {**RANDOM, "random_number": {"from": "$n$", "to": "$n$"}}),
        ("set_variable", {**RANDOM, "random_number": {"from": "3", "to": "3"}}),
        ("rate_limit", {"period": "60", "count": "$n$"}),
        *(("modify_response", {"content": "c", "status": status}) for status in (299, "200 OK", "204", "1000", "99", "0", "-1", "$n$")),
        ("modify_response", {"headers": "X-A: b c\r\nSet-Cookie: a=b\nSet-Cookie: c=d"}),
        ("modify_response", {"headers": "HTTP/1.1 200 OK\nX-A: 1"}),
        ("modify_response", {"headers": '{\n  "X-A": "b"\n}'}),
        ("modify_response", {"headers": '{ "X-A": "b", "X-B": "c" }'}),  # not tried live, without the blanks it was
        ("conditions", {**CONDITIONS, "conditions": [{"input": 5, "operator": "ex", "value": ""}]}),
        ("conditions", {**CONDITIONS, "conditions": {"1": ROW, "3": ROW}}),
    ],
)
def test_parameters_that_worked_live_are_accepted(name: str, parameters: dict) -> None:
    """The first of http and of set_variable is what the web app saves."""
    assert action_types.unusable(name, parameters) is None


def test_a_condition_may_compare_with_an_empty_text() -> None:
    """Live: `value` "" asks whether the input is empty. For other types the API calls an empty text missing."""
    action_types.validate_action("condition", {"input": "", "operator": "eq", "value": "", "action": "stop"})
    with pytest.raises(ValidationError, match="needs parameters: value"):
        action_types.validate_action("condition", {"input": "", "operator": "eq", "action": "stop"})
    with pytest.raises(ValidationError, match="needs parameters: default"):
        action_types.validate_action("text_map", {**MAP, "default": ""})


def test_a_schema_in_a_form_that_was_never_tried_is_left_to_webhook_site() -> None:
    """The docs allow a URL, and the parameter is optional."""
    for schema in ("https://example.com/schema.json", ""):
        assert action_types.unusable("validate_json", {"source": "{}", "schema": schema}) is None


def test_a_type_that_is_newer_than_the_reference_is_left_to_webhook_site() -> None:
    assert action_types.unusable("brand_new", {"headers": {}}) is None
    action_types.validate_action("brand_new", {})
    with pytest.raises(ValidationError, match="no custom action type 'http_request'. Did you mean: http"):
        action_types.describe("http_request")


@pytest.mark.parametrize(
    ("works", "patterns"),
    [
        (True, ["/^[a-z]+$/", "/a/i", "[a-z]", "(foo|bar)", "{^a{2}$}", "<a>", "#a#", "~a~u", " /a/", "/a/ ", "_a_", "/a\\//", "%a%", '"a"', "(a(b)c)", "*a*", "-a-"]),
        (False, ["^[a-z]+$", "[a-z]+", "(foo)(bar)", "\\d+", "abc", ".*", ".*foo.*", "/a", "/a/g", "", "/a\\/", "(a\\)", "((a)", "/a/b/", "\\a\\"]),
    ],
)
def test_the_delimiters_of_a_regex_are_found_as_php_finds_them(works: bool, patterns: list[str]) -> None:
    """What preg_match said to each in PHP itself. Live, a condition with a broken one failed and the action behind it ran."""
    for pattern in patterns:
        parameters = {**CONDITIONS, "conditions": [{**ROW, "operator": "regex", "value": pattern}]}
        assert (action_types.unusable("conditions", parameters) is None) is works, pattern
        assert action_types.unusable("conditions", {**parameters, "conditions": [{**ROW, "value": pattern}]}) is None
    for pattern in ("$request.query.pattern$", "$start$.*$end$"):  # only webhook.site knows what they stand for
        parameters["conditions"][0]["value"] = pattern
        assert action_types.unusable("conditions", parameters) is None


def test_the_examples_and_every_operator_are_accepted() -> None:
    types = action_types.all_types()
    examples = {name: entry["example"] for name, entry in types.items() if "example" in entry}
    assert len(examples) >= 39 and not {name: why for name, example in examples.items() if (why := action_types.unusable(name, example))}
    assert types["condition"]["params"]["operator"]["in"] == ["eq", "neq", "sw", "ew", "ct", "nct", "gt", "gte", "lt", "lte"]
    operators = types["conditions"]["params"]["conditions.*.operator"]["in"]
    assert len(operators) == 24
    action_types.validate_action("conditions", {**CONDITIONS, "conditions": [{**ROW, "operator": operator, "value": "/a/"} for operator in operators]})


def test_the_generator_shows_the_settings_of_set_variable_as_objects() -> None:
    """Live: webhook.site passes over a list of them, and a list for random_number breaks the URL."""
    from scripts.gen_action_types import parse

    documented = "### `set_variable`\n- `mode`: string\n- `random`: array\n- `random.*.length`: int, max:10000\n- `date.*.format`: string"
    params = parse(documented)["set_variable"]["params"]
    assert params["random.length"]["max"] == 10000 and "date.format" in params and not any("*" in param for param in params)
    assert params["random"]["type"] == params["random_number"]["type"] == "object"


def test_the_catalogue_has_what_the_generator_adds() -> None:
    from scripts.gen_action_types import apply_live_additions

    generated = json.loads(json.dumps(action_types.all_types()))
    apply_live_additions(generated)
    assert generated == action_types.all_types(), "run scripts/gen_action_types.py after a change of LIVE_ADDITIONS"


def test_variables_reference_lists_verified_base_variables() -> None:
    ref = action_types.variables_reference()
    names = {item["name"] for item in ref["base_variables"]}
    assert {"request.method", "request.query.<name>", "request.form.<name>", "request.checks.<name>"} <= names
    assert ".json_format" in ref["modifiers"]["available"]


@pytest.mark.asyncio
async def test_manage_custom_actions_serves_reference_without_a_token() -> None:
    import server
    from models.app_context import AppContext

    fields = ("client", "webhooks", "requests", "bounty", "account", "actions", "schedules", "databases")
    app = AppContext(**{name: MagicMock(name=name) for name in fields})
    app.account.live_variables = AsyncMock(return_value=["request.method", "request.uuid"])
    ctx = type("Ctx", (), {"request_context": type("RC", (), {"lifespan_context": app})()})()
    fn = server.mcp._tool_manager.get_tool("manage_custom_actions").fn  # type: ignore[attr-defined]

    listing = await fn(action="types", ctx=ctx)
    assert listing["success"] is True and len(listing["types"]) >= 63
    one = await fn(action="types", ctx=ctx, type="modify_response")
    assert one["params"]["content"]["required"] is False and one["verified"]["status"] == "ok"
    variables = await fn(action="variables", ctx=ctx)
    assert any(v["name"] == "request.method" for v in variables["base_variables"])
    assert variables["live_base_variable_names"] == ["request.method", "request.uuid"]

    bad = await fn(action="create", ctx=ctx, webhook_token=TOKEN, type="http", parameters={})
    assert bad["success"] is False and "needs parameters: url" in bad["message"]
    unknown = await fn(action="types", ctx=ctx, type="htp")
    assert unknown["success"] is False and "Did you mean: http" in unknown["message"]
    no_token = await fn(action="list", ctx=ctx)
    assert no_token["success"] is False and "webhook_token is required" in no_token["message"]
    assert not app.actions.method_calls


def _tool_with(name: str, service: str, *methods: str) -> tuple[Callable[..., Awaitable[dict[str, Any]]], AsyncMock]:
    """A tool as the server calls it, and what stands in for these methods of its service."""
    import server
    from models.app_context import AppContext
    from models.schemas import ToolResult

    fields = ("client", "webhooks", "requests", "bounty", "account", "actions", "schedules", "databases")
    app = AppContext(**{field: MagicMock(name=field) for field in fields})
    saved = AsyncMock(return_value=ToolResult(success=True, message="saved"))
    for method in methods:
        setattr(getattr(app, service), method, saved)
    ctx = type("Ctx", (), {"request_context": type("RC", (), {"lifespan_context": app})()})()
    return functools.partial(server.mcp._tool_manager.get_tool(name).fn, ctx=ctx), saved  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "update", "test"])
async def test_an_action_of_a_type_the_reference_does_not_have_is_sent(action: str) -> None:
    """webhook.site's own editor has 13 more types than the reference."""
    fn, sent = _tool_with("manage_custom_actions", "actions", action)
    given = {"webhook_token": TOKEN, "action_id": TOKEN, "type": "google_sheets_find_row", "parameters": {"spreadsheet_id": "s"}}
    assert (await fn(action=action, **given))["success"] is True
    assert (sent.call_args.kwargs["type"], sent.call_args.kwargs["parameters"]) == (given["type"], given["parameters"])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "update"])
async def test_the_actions_a_list_shows_are_accepted_for_a_template(action: str) -> None:
    """Live: webhook.site lists an action without parameters with [], and takes that back."""
    fn, saved = _tool_with("manage_templates", "account", "create_template", "update_template")
    gate = "6daee8d0-8234-4761-9350-ba5df7b40bd5"
    listed = [
        {"uuid": gate, "type": "conditions", "order": 1, "condition": None, "parameters": CONDITIONS, "name": None, "queue": False},
        {"uuid": TOKEN, "type": "stop", "order": 2, "condition": gate, "parameters": [], "name": "Stop", "queue": False},
        {"type": "google_sheets_find_row", "order": 3, "parameters": {"spreadsheet_id": "s"}},
        {"type": "condition", "order": 4, "parameters": {"operator": "ct", "value": "x", "action": "stop"}},  # compares the body
    ]
    assert (await fn(action=action, template_id=1, name="t", actions=listed))["success"] is True
    assert saved.call_args.kwargs["actions"] == listed
    upper = [{**listed[0], "uuid": gate.upper()}, {**listed[1], "condition": gate.upper()}]  # live: "not included in the template"
    await fn(action=action, template_id=1, name="t", actions=upper)
    assert saved.call_args.kwargs["actions"] == listed[:2]
    refused = await fn(action=action, template_id=1, name="t", actions=[listed[0], {**listed[1], "parameters": "{}"}])
    assert refused["success"] is False and "The parameters of action 2 must be an object" in refused["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "update"])
async def test_a_template_with_unusable_parameters_is_refused(action: str) -> None:
    """Live: the API saved such a template, and the URL that includes it answered every request with a 500."""
    fn, saved = _tool_with("manage_templates", "account", "create_template", "update_template")
    step = {"type": "conditions", "order": 1, "parameters": {**CONDITIONS, "conditions": [{"input": "$a$", "operator": "ex"}]}}
    refused = await fn(action=action, template_id=1, name="t", actions=[step])
    assert refused["success"] is False and "conditions.*.value in every row" in refused["message"] and not saved.called
    step["parameters"] = CONDITIONS
    assert (await fn(action=action, template_id=1, name="t", actions=[step, {"order": 2}]))["success"] is True
    assert (await fn(action=action, template_id=1, name="t"))["success"] is True
