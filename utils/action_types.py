"""Reference for webhook.site Custom Action types and variables, verified against the live API.

``action_types.json`` is generated from webhook.site's action-types reference
(scripts/gen_action_types.py) and annotated by scripts/verify_action_types.py,
which runs every type through the real test-action endpoint. Each entry carries:

* ``params``: documented parameters with ``required`` (docs) and ``required_live``
  (the API refused the call without it, even though the docs say optional)
* ``verified``: ``ok`` (ran), ``runtime_error`` (accepted, external host failed),
  ``needs_provider`` (needs a provider connected in the Control Panel),
  ``server_error`` (the API returned 500 for a minimal payload)
* ``example``: parameters that the API accepted
"""

from __future__ import annotations

import difflib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from utils.validation import ValidationError

DATA_PATH = Path(__file__).with_name("action_types.json")

STATUS_TEXT = {
    "ok": "verified working",
    "runtime_error": "parameters accepted; fails only when the external host or resource is unreachable",
    "needs_provider": "needs a provider connected in the webhook.site Control Panel",
    "server_error": "the API returned 500, as the URL would for every request; run it with action='test' before you save it",
    "validation_error": "the API rejected the documented minimal payload",
}

# Base variables, checked live on 2026-09-03 with a log action (see the docs' variables page).
BASE_VARIABLES = [
    ("request.uuid", "all", "Request UUID"),
    ("request.token_id", "all", "Token UUID"),
    ("request.content", "all", "Body (web) or raw email"),
    ("request.date", "all", "Created at, Y-m-d H:i:s"),
    ("request.timestamp", "all", "Created at, unix seconds"),
    ("request.sorting", "all", "Created at, unix microseconds (precise ordering; seen in test-action variables)"),
    ("request.hostname", "all", "Host the request hit"),
    ("request.header.<name>", "all", "One variable per header, lowercase name"),
    ("request.size", "all", "Body size in bytes"),
    ("request.type", "all", "web, email or dns"),
    ("request.file.<field>.filename|size|content|content_type|id|link", "all", "Uploaded files / attachments"),
    ("request.query.<name>", "web", "One variable per query-string key"),
    ("request.form.<name>", "web", "One variable per form field"),
    ("request.ip", "web", "Client IP"),
    ("request.user_agent", "web", "User-Agent header"),
    ("request.url", "web", "Full URL"),
    ("request.path", "web", "Sub-path after the token, default /"),
    ("request.query", "web", "Full query string"),
    ("request.method", "web", "HTTP method"),
    ("request.sender", "email", "Envelope sender"),
    ("request.message_id", "email", "Message-ID"),
    ("request.text_content", "email", "Plain text (HTML converted)"),
    ("request.html_content", "email", "HTML part"),
    ("request.destinations", "email", "Recipients, comma separated"),
    ("request.checks.<name>", "email", "spam, virus, spf, dkim, dmarc as true/false"),
    ("error.<order>", "all", "Error text of the action with that order, when it failed"),
]
MODIFIERS = [
    ".json", ".json_format", ".html_encode", ".html_decode", ".html_strip",
    ".base64_encode", ".base64_decode", ".url_encode", ".url_decode", ".upper", ".lower",
]


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def all_types() -> dict[str, dict[str, Any]]:
    return load()["types"]


def required_params(entry: dict[str, Any]) -> list[str]:
    """Top-level required parameters; nested ones (conditions.*.input) are left to the API."""
    return [
        name
        for name, spec in entry["params"].items()
        if (spec.get("required") or spec.get("required_live")) and "." not in name and "*" not in name
    ]


def summarise(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    """One line per type for the catalogue view."""
    verified = entry.get("verified", {})
    return {
        "type": name,
        "description": entry.get("description", ""),
        "required": required_params(entry),
        "optional": [p for p in entry["params"] if p not in required_params(entry) and "." not in p and "*" not in p],
        "status": verified.get("status"),
    }


def describe(name: str) -> dict[str, Any]:
    """Full parameter reference for one type; raises ValidationError with suggestions if unknown."""
    entry = _lookup(name)
    verified = entry.get("verified", {})
    params = {}
    for param, spec in entry["params"].items():
        detail: dict[str, Any] = {"required": bool(spec.get("required") or spec.get("required_live"))}
        if spec.get("type"):
            detail["type"] = spec["type"]
        for key in ("in", "min", "max", "default", "required_if", "required_without", "notes", "live_note"):
            if key in spec:
                detail[key] = spec[key]
        params[param] = detail
    result: dict[str, Any] = {
        "type": name,
        "description": entry.get("description", ""),
        "params": params,
        "verified": {
            "status": verified.get("status"),
            "meaning": STATUS_TEXT.get(verified.get("status", ""), "not verified"),
            "checked_at": verified.get("checked_at"),
            "output": verified.get("message"),
        },
    }
    if entry.get("note"):
        result["note"] = entry["note"]
    if entry.get("example"):
        result["example_parameters"] = entry["example"]
    return result


def variables_reference() -> dict[str, Any]:
    return {
        "syntax": "Wrap a variable in dollar signs: $request.content$. Escape with backslashes to keep a literal.",
        "base_variables": [{"name": n, "for": scope, "meaning": m} for n, scope, m in BASE_VARIABLES],
        "modifiers": {"syntax": "$name.modifier$", "available": MODIFIERS},
        "action_outputs": "Actions that set variable_name expose their result as $variable_name$; extract/split/get-requests with repeat expose $name.0.field$, $name.1.field$ ... or loop per item.",
        "global_variables": "Global Variables (manage_global_variables) are available everywhere as $name$.",
    }


# webhook.site saves parameters in any form. With most of the wrong ones the URL then answers every request with a 500 and
# stores none of them, the others are passed over or fail each time. All that follows was seen live on 2026-12-23. Which
# parameter is a text, a list or an object is right in the reference: /templates refuses all others, for every type.
NUMBERS = {  # they must be numbers, and only for VARIABLE_NUMBERS a $variable$ is replaced
    "http": ("retry.retries", "retry.delay"),
    "rate_limit": ("period", "count"),
    "set_variable": ("random.length", "random_number.from", "random_number.to"),
    "webhook_get_requests": ("max",),
}
VARIABLE_NUMBERS = ("count", "random_number.from", "random_number.to")
# An unknown operator breaks a condition or never matches, an unknown action never stops, with an unknown mode only the
# last row of conditions counts, and pdf_generate answers with a 500.
KNOWN_ONLY = {
    "condition": ("operator", "action"),
    "conditions": ("conditions.*.operator", "mode", "action"),
    "pdf_generate": ("mode",),
    "set_variable": ("date.format",),
    "text_map": ("operator",),
}
MODE_SETTINGS = ("multipart", "urlencoded", "random", "random_number", "date")  # they count in the mode of the same name
NUMBER = re.compile(r"\s*-?\d+(\.\d+)?\s*")
VARIABLE = re.compile(r"\$[\w.-]+\$")


def _rows(value: Any) -> list[Any]:
    """The rows of a list. PHP turns one with gaps into an object with number keys; anything else is no list of rows."""
    if isinstance(value, dict) and all(key.isdigit() for key in value):
        return list(value.values())
    return value if isinstance(value, list) else [None]


def _values(parameters: dict[str, Any], param: str) -> list[Any]:
    """What is given for a parameter of the reference, None if nothing is. One with a * has a value per row."""
    found: list[Any] = [parameters]
    for key in param.split("."):
        if key == "*":
            found = [row for rows in found if rows is not None for row in _rows(rows)]
        else:
            found = [value.get(key) if isinstance(value, dict) else None for value in found]
    return found


def _is_regex(text: str) -> bool:
    """Whether PHP finds the delimiters of a regex, as in /^[a-z]+$/i, and only modifiers behind them (compared with PHP)."""
    start, rest = text.lstrip()[:1], text.lstrip()[1:]
    if not start or start.isalnum() or start == "\\":
        return False
    end = dict(zip("([{<", ")]}>")).get(start, start)
    depth = 1
    for part in re.finditer(r"\\.|.", rest, re.DOTALL):  # an escaped character does not count
        if part.group() == end:
            depth -= 1
        elif part.group() == start:
            depth += 1
        if not depth:
            return re.fullmatch(r"[imsxnuADJSUX\s]*", rest[part.end():]) is not None
    return False


def _is_schema(text: str) -> bool:
    """Whether validate_json can read a schema: JSON that is not null, or a URL."""
    if not text or VARIABLE.search(text) or text.startswith(("http://", "https://")):
        return True
    try:
        return json.loads(text) is not None
    except ValueError:
        return False


def broken_condition(name: str, parameters: dict[str, Any]) -> str | None:
    """Why a condition breaks, None if it does not. What depends on a broken one runs as if it had passed (seen live)."""
    if name == "condition" and "operator" in parameters:
        known = all_types()[name]["params"]["operator"]["in"]
        return None if parameters["operator"] in known else "type condition does not know its operator"
    if name == "conditions":
        rows = zip(_values(parameters, "conditions.*.operator"), _values(parameters, "conditions.*.value"))
        for value in (str(value) for operator, value in rows if operator == "regex"):
            if not VARIABLE.search(value) and not _is_regex(value):
                return (f"PHP cannot read the regex '{value}': it needs delimiters, as in /^[a-z]+$/, a backslash before "
                        "each one inside, and behind them only modifiers such as i (there is no g)")
    return None


def _broken_answer(parameters: dict[str, Any]) -> str | None:
    """Why what modify_response sets cannot be sent, None if it can. The caller gets a 502 or no answer (seen live)."""
    if re.match(r"\s*1\d\d(?!\d)", str(parameters.get("status"))):
        return f"no answer can have the status {parameters['status']}"
    headers = str(parameters.get("headers") or "")
    lines = headers.splitlines()
    if headers.lstrip().startswith("{"):  # webhook.site takes JSON too (seen live)
        try:
            lines = [f"{name}: {value}" for name, value in json.loads(headers).items()]
        except ValueError:
            lines = []
    for line in lines:
        name, colon, _ = line.partition(":")
        if colon and len(name.split()) != 1:
            return f"the header '{line}' has " + ("a blank in its name" if name.strip() else "no name")
    return None


def _notes(spec: dict[str, Any]) -> str:
    return f" ({'; '.join(spec['notes'])})" if spec.get("notes") else ""


def _need(name: str, param: str, value: Any) -> str | None:
    """What a parameter has to be, None if the value fits."""
    entry = all_types()[name]
    spec = entry["params"][param]
    if value is None:
        if "*" in param and (spec["required"] or "required_if" in spec):
            return "in every row"
        return "to be set" if param == "provider_id" and spec.get("required_live") else None  # the API saves it without
    if spec["type"] == "object":
        # false and "" switch auth and retry off. What the mode asks for has to be there.
        return None if isinstance(value, dict) or value == [] or (not value and param not in MODE_SETTINGS) else "as an object"
    if spec["type"] == "array":
        if any(other.startswith(f"{param}.*.") for other in entry["params"]):
            return None if all(isinstance(row, dict) for row in _rows(value)) else "as a list of objects"
        return None if isinstance(value, (list, dict)) else "as a list"
    if param in NUMBERS.get(name, ()):
        if NUMBER.fullmatch(str(value)) or (param in VARIABLE_NUMBERS and "$" in str(value)):
            return None
        return "as a number"
    if isinstance(value, (list, dict)):
        return {"int": "as a number", "number": "as a number", "bool": "as true or false"}.get(spec["type"], "as text")
    if param in KNOWN_ONLY.get(name, ()) and value not in spec["in"] and (value != "" or spec["required"]):
        others = all_types()["conditions"]["params"]["conditions.*.operator"]["in"]
        hint = ". Type 'conditions' knows it" if (name, param) == ("condition", "operator") and value in others else ""
        return f"to be one of {', '.join(spec['in'])}, not '{value}'{hint}"
    if (name, param) == ("validate_json", "schema") and isinstance(value, str) and not _is_schema(value):
        return "as JSON or a URL"
    return None


def unusable(name: str, parameters: dict[str, Any]) -> str | None:
    """Why webhook.site cannot use parameters that it would save all the same, None if it can."""
    entry = all_types().get(name)
    if entry is None:
        return None  # newer than the reference
    mode = parameters.get("mode")
    for param, spec in entry["params"].items():
        setting, _, field = param.partition(".")
        if setting in MODE_SETTINGS and mode != setting and (field or not parameters.get(setting)):
            continue
        if field and setting == "retry" and not _values(parameters, "retry.enabled")[0]:
            continue
        for value in _values(parameters, param):
            need = _need(name, param, value)
            if need:
                return f"Custom action '{name}' needs {param} {need}{_notes(spec)}"
    if name == "set_variable" and mode == "random_number":
        ends = [_values(parameters, f"random_number.{end}")[0] for end in ("from", "to")]
        numbers = [float(end) for end in ends if NUMBER.fullmatch(str(end))]
        if None in ends or numbers != sorted(numbers):
            return "Custom action 'set_variable' needs random_number with from and to, the lower one first"
    broken = _broken_answer(parameters) if name == "modify_response" else broken_condition(name, parameters)
    return f"Custom action '{name}' breaks: {broken}" if broken else None


def require_usable(name: str, parameters: dict[str, Any]) -> None:
    """Reject parameters that webhook.site would save but cannot use."""
    reason = unusable(name, parameters)
    if reason:
        raise ValidationError(reason)


def validate_action(name: str, parameters: dict[str, Any] | None) -> None:
    """Reject missing required and unusable parameters. A type the reference does not have is left to the API."""
    entry = all_types().get(name)
    if entry is None or parameters is None:
        return
    # The API calls an empty text missing, except in a condition, which compares with it.
    nothing = (None,) if name == "condition" else (None, "")
    missing = [f"{p}{_notes(entry['params'][p])}" for p in required_params(entry) if parameters.get(p) in nothing]
    if missing:
        raise ValidationError(
            f"Custom action '{name}' needs parameters: {', '.join(missing)}. "
            f"Call manage_custom_actions(action='types', type='{name}') for the reference."
        )
    require_usable(name, parameters)


def _lookup(name: str) -> dict[str, Any]:
    if name not in all_types():
        raise ValidationError(not_in_reference(name))
    return all_types()[name]


def not_in_reference(name: str) -> str:
    """What to say about a type the reference does not have: it is misspelt, or newer."""
    types = all_types()
    lowered = name.lower()
    by_affix = [t for t in types if lowered.startswith(t) or t.startswith(lowered) or t in lowered]
    close = by_affix + [t for t in difflib.get_close_matches(lowered, list(types), n=3, cutoff=0.5) if t not in by_affix]
    hint = f" Did you mean: {', '.join(close[:3])}?" if close else ""
    return f"The reference has no custom action type '{name}'.{hint} Call manage_custom_actions(action='types') for the list."
