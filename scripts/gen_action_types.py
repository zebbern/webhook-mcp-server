"""Generate utils/action_types.json from webhook.site's action-types reference.

Usage:
    python scripts/gen_action_types.py path/to/docs/api/action-types.md

The markdown lists one `### \\`type\\`` heading per action type followed by
`- \\`param\\`: constraints` bullets. Constraints are Laravel-style validation
rules (``**required**``, ``string``, ``in:a,b``, ``min:1``, ``nullable``,
``required_if:mode,multipart`` ...). The live verification results in
``verified`` are merged in by scripts/verify_action_types.py and preserved here.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "utils" / "action_types.json"

HEADING = re.compile(r"^### `([a-z0-9_]+)`\s*$")
PARAM = re.compile(r"^- `([a-z0-9_.*]+)`:\s*(.+?)\s*$")
NO_PARAMS = re.compile(r"^\*No parameters for `([a-z0-9_]+)`\.\*$")
TYPE_WORDS = {"string", "int", "integer", "number", "numeric", "bool", "boolean", "array", "url"}

# Short, model-facing descriptions for the types people reach for most.
DESCRIPTIONS = {
    "modify_response": "Set the HTTP response (body, status, headers) the URL returns for this request; `stop` ends the chain.",
    "http": "Send an HTTP request to any URL (forward, JSON, multipart, urlencoded); response goes into $variable_name$.",
    "send_request": "Simpler HTTP request action (legacy); prefer `http`.",
    "script": "Run WebhookScript (webhook.site's scripting language); use echo(), respond(), var(), set().",
    "javascript": "Run JavaScript; access variables and set the response from code.",
    "extract_jsonpath": "Pull a value out of JSON with a JSONPath expression into $variable_name$.",
    "extract_regex": "Capture a regex match from the request into $variable_name$.",
    "extract_xpath": "Pull a value out of XML/HTML with XPath into $variable_name$.",
    "auto_json": "Register every JSON field of the body as a variable (optionally under a name prefix).",
    "condition": "Compare `input` with `value` using `operator`; `action` stop/continue/noop decides what happens when it passes.",
    "conditions": "Several conditions with mode one/all/none; `action` stop/continue/noop when they pass.",
    "rate_limit": "Reject requests beyond `count` per `period` seconds (optionally per `key`).",
    "log": "Write text or markdown to the request's action log.",
    "set_variable": "Set a runtime variable (text, random string, or formatted date).",
    "store_global_variable": "Persist a value as a Global Variable shared by all URLs.",
    "send_email": "Send an email from webhook.site (also fires on incoming emails: guard with a condition on $request.type$).",
    "send_email_smtp": "Send an email through your own SMTP server.",
    "slack_send_message": "Post to a Slack incoming webhook URL.",
    "discord_send_message": "Post to Discord through a connected provider.",
    "ntfy": "Push a notification to an ntfy.sh topic.",
    "dont_save": "Do not store this request in the history.",
    "stop": "Stop running further actions.",
    "sleep": "Pause for `delay` seconds before continuing.",
    "auth_basic": "Require HTTP Basic auth on the URL.",
    "template": "Include the actions of a saved Template.",
    "webhook_get_requests": "Fetch requests of another token into $variable_name$ (can repeat over them).",
    "text_replace": "Replace substrings in `source`.",
    "text_split": "Split `source` on `delimiter` (can repeat over the parts).",
    "text_map": "Map `source` to another value through a lookup table.",
    "text_encrypt": "AES-encrypt `source` with `password`.",
    "text_decrypt": "Decrypt text produced by text_encrypt.",
    "pdf_generate": "Render HTML or markdown to a PDF file variable.",
    "image_resize": "Resize an uploaded image.",
    "database": "Run SQL on your own MySQL/Postgres/SQL Server.",
}

PROVIDER_TYPES_NOTE = "Needs a provider connected in the webhook.site Control Panel (provider_id)."

# Parameters the docs call optional but the live API insists on (seen 2026-09-03, provider_id on 2026-12-23).
LIVE_REQUIRED = {
    ("condition", "value"): "test-action returned 500 without it",
    ("condition", "input"): "without it the API compares the request body, not what you meant",
    ("microsoft_drive_download", "variable_name"): "API answered 'Missing parameter: variable_name'",
    ("text_map", "default"): "API answered 'Missing parameter: default' for an empty string",
    ("sftp_download", "provider_id"): "without it the URL answers every request with a 500",
    ("sftp_upload", "provider_id"): "without it the URL answers every request with a 500",
    ("ssh_run_command", "provider_id"): "the action failed without it: 'Missing provider ID'",
}

# Parameter values and parameters missing from the API reference. Sources: the
# webhook.site frontend bundle (operator/mode maps, default parameter shapes)
# and live test-action runs on 2026-09-03.
COMPARISONS = ["eq", "neq", "sw", "ew", "ct", "nct", "gt", "gte", "lt", "lte"]
CONDITIONS_OPERATORS = COMPARISONS + ["ex", "false", "true", "num", "int", "float", "json", "email", "domain", "url",
                                      "nex", "null", "nnull", "regex"]
SFTP_LOGIN = {
    "params": {"provider_id": {"notes": ["\"password\" to log in with username and password, as webhook.site's own editor sends it "
                                         "(not verified live); otherwise the id of a provider"]}},
    "note": "provider_id is \"password\" or the id of a provider connected in the webhook.site Control Panel.",
}
COMPARISON_MEANINGS = ("eq is equal to, neq is not equal to, sw starts with, ew ends with, ct contains, nct does not "
                       "contain, gt/gte/lt/lte compare numbers")
NO_VARIABLE = "A $variable$ is not replaced here"
HEADER_LINES = "One 'Name: value' per line"
LIVE_ADDITIONS: dict[str, dict] = {
    "set_variable": {
        "params": {
            "mode": {"in": ["text", "random", "random_number", "date", "math"],
                     "notes": ["math evaluates `value` (+ - * / % ^, round(), min(), if(a > b, x, y) ...): '1 + 2' set 3 live",
                               "random_number needs random_number.from/to"]},
            "random.length": {"notes": [NO_VARIABLE]},
            "date.format": {"notes": ["Any other gives iso8601"]},
            "date.user_format": {"notes": ["Had no effect live on 2026-12-23: format user gave iso8601"]},
            "random_number": {"required": False, "type": "object", "notes": ["{\"from\": 1, \"to\": 10} for mode random_number"]},
            "random_number.from": {"required": False, "type": "int"},
            "random_number.to": {"required": False, "type": "int"},
        },
    },
    "http": {
        "params": {
            "headers": {"notes": [HEADER_LINES]},
            "multipart.*.name": {"required_if": "mode,multipart"},
            "multipart.*.content": {"required_if": "mode,multipart", "notes": ["The action fails on an empty one"]},
            "retry.retries": {"notes": [NO_VARIABLE]},
            "retry.delay": {"notes": [NO_VARIABLE]},
        },
    },
    "webhook_get_requests": {"params": {"max": {"notes": [NO_VARIABLE]}}},
    "sftp_download": SFTP_LOGIN,
    "sftp_upload": SFTP_LOGIN,
    "rabbitmq_get": {"note": "While its host cannot be reached, the URL answers every request with a 500 and stores none (live)."},
    "condition": {
        "params": {"operator": {"in": COMPARISONS}},  # the docs named 20, the other ten broke live on 2026-12-23
        "note": "Single condition; any other operator breaks it with 'Unknown operator'. Prefer `conditions`, which knows 14 more. "
                + COMPARISON_MEANINGS,
    },
    "conditions": {
        "params": {
            "mode": {"notes": ["one: at least one matches"]},
            "conditions.*.input": {"required": True, "type": "string", "notes": ["Variables are replaced in input and value"]},
            "conditions.*.operator": {"required": True, "type": "string", "in": CONDITIONS_OPERATORS},
            "conditions.*.value": {"required": True, "type": "string", "notes": [
                "regex values need delimiters: /^[a-z]+$/", "\"\" for an operator that does not use it"]},
        },
        "note": "action noop keeps the result for other actions' `condition` link; stop halts when matched; "
                "continue halts when NOT matched. " + COMPARISON_MEANINGS + ", ex variable exists, nex variable missing, "
                "num/int/float, json, email, domain, url, regex matches a /delimited/ PCRE pattern. true/false test the "
                "value of a $variable$: 0, empty and JSON false are false, plain text and unknown variables are true. "
                "null/nnull test for JSON null; nnull wants the variable name without $. Only the comparisons and regex use `value`.",
    },
    "text_map": {
        "params": {"operator": {"in": COMPARISONS,
                                "notes": ["Compared against each mapping's `from`; ew/ct matched live, spelled-out names do not"]},
                   "mappings.*.from": {"required": True, "type": "string"},
                   "mappings.*.to": {"required": False, "type": "string"}},
    },
    "text_replace": {
        "params": {"replacements.*.from": {"required": True, "type": "string"},
                   "replacements.*.to": {"required": True, "type": "string", "notes": ["\"\" removes the text"]}},
    },
    "database": {
        "params": {
            "type": {"in": ["whdb", "mysql", "pgsql", "sqlsrv"]},
            "host": {"required": False, "notes": ["Required for mysql/pgsql/sqlsrv (the API checks), not for whdb"]},
            "database": {"required": False, "notes": ["Required for mysql/pgsql/sqlsrv, not for whdb"]},
            "username": {"required": False, "notes": ["Required for mysql/pgsql/sqlsrv, not for whdb"]},
            "params": {"required": False, "notes": ["Always send it, [] when the statement has no placeholders: whdb fails with 'Undefined array key \"params\"' otherwise"]},
            "db_id": {"required": False, "type": "int",
                      "notes": ["Webhook.site Database id (manage_databases) for type whdb; without it the API answers "
                                "'Undefined array key \"db_id\"'"]},
        },
        "note": "type whdb queries a Webhook.site Database (no host/credentials needed); the others need your own server.",
    },
    "send_request": {"note": "Legacy: the editor no longer offers it; the API still creates it. Use `http`."},
    "modify_response": {
        "params": {"headers": {"notes": [HEADER_LINES]}, "status": {"notes": ["Without a number in front it is the default status"]}},
        "note": "The editor does not allow queue=true here (a queued run cannot change the response).",
    },
    "dont_save": {"note": "The editor does not allow queue=true here."},
    "rate_limit": {
        "params": {"period": {"notes": ["In seconds", NO_VARIABLE]}},
        "note": "The editor does not allow queue=true here. Blocked requests get 429 and are not saved.",
    },
}


def apply_live_additions(types: dict) -> None:
    if "set_variable" in types:
        # The docs wrote random.*.length until December 2026, but it is one object: webhook.site itself calls it random.length.
        settings = types["set_variable"]["params"]
        types["set_variable"]["params"] = {param.replace(".*.", "."): spec for param, spec in settings.items()}
    for name, extra in LIVE_ADDITIONS.items():
        entry = types.setdefault(name, {"params": {}, "description": ""})
        if extra.get("note"):
            entry["note"] = extra["note"]
        for param, add in extra.get("params", {}).items():
            spec = entry["params"].setdefault(param, {"required": False, "type": None})
            for key, value in add.items():
                if key == "notes":
                    spec["notes"] = list(dict.fromkeys(spec.get("notes", []) + value))
                else:
                    spec[key] = value
    for entry in types.values():
        for param in entry["params"]:
            parent, _, field = param.rpartition(".")
            if parent in entry["params"] and field != "*" and not parent.endswith("*"):
                entry["params"][parent]["type"] = "object"  # the docs call both a list and an object an array


# Types the API reference page left out until December 2026; verified live.
EXTRA_TYPES = {
    "mock": {
        "params": {
            "source": {"required": True, "type": "string", "notes": ["OpenAPI/Swagger spec as JSON or YAML, or a URL to one"]},
            "path": {"required": False, "type": "string", "notes": ["Path to match, e.g. https://example.com$request.path$"]},
        },
        "description": "Turn the URL into a mock server for an OpenAPI/Swagger spec: responses follow the spec's paths and schemas.",
    },
    "validate_json": {
        "params": {
            "source": {"required": True, "type": "string", "notes": ["JSON text to validate, e.g. $request.content$"]},
            "schema": {"required": False, "type": "string", "notes": ["JSON Schema text or URL"]},
        },
        "description": "Check that `source` is valid JSON (optionally against a JSON Schema); sets $validator.count$ and $validator.errors$, errors the action on failure.",
    },
}


def parse_rules(rules: str) -> dict:
    spec: dict = {"required": False, "type": None}
    # Rules are separated by ", " while in:/required_if: lists use bare commas.
    for raw in rules.split(", "):
        token = raw.replace("*", "").strip()
        low = token.lower()
        if not token:
            continue
        if low.startswith("required_if:"):
            spec["required_if"] = token.split(":", 1)[1]
        elif low.startswith("required_without:"):
            spec["required_without"] = token.split(":", 1)[1]
        elif low == "required" or low.endswith("_required"):
            spec["required"] = True
            if "_" in low and low.split("_")[0] in TYPE_WORDS:
                spec["type"] = low.split("_")[0]
        elif low.startswith("in:"):
            spec["in"] = [option.strip() for option in token[3:].split(",")]
        elif low.startswith("min:"):
            spec["min"] = int(token[4:])
        elif low.startswith("max:"):
            spec["max"] = int(token[4:])
        elif low.startswith("default:"):
            spec["default"] = token[8:]
        elif low == "nullable":
            spec["nullable"] = True
        elif low in TYPE_WORDS:
            spec["type"] = {"integer": "int", "numeric": "number", "boolean": "bool"}.get(low, low)
        else:
            spec.setdefault("notes", []).append(token)
    return spec


def parse(markdown: str) -> dict[str, dict]:
    types: dict[str, dict] = {}
    current: str | None = None
    for line in markdown.splitlines():
        heading = HEADING.match(line.strip())
        if heading:
            current = heading.group(1)
            types[current] = {"params": {}}
            continue
        if current is None:
            continue
        if NO_PARAMS.match(line.strip()):
            continue
        param = PARAM.match(line.strip())
        if param:
            name, rules = param.groups()
            types[current]["params"][name] = parse_rules(rules)
    for name, entry in types.items():
        entry["description"] = DESCRIPTIONS.get(name, name.replace("_", " ").capitalize())
        if "provider_id" in entry["params"]:
            entry["note"] = PROVIDER_TYPES_NOTE
    for name, entry in EXTRA_TYPES.items():
        types.setdefault(name, json.loads(json.dumps(entry)))
    for (type_name, param), reason in LIVE_REQUIRED.items():
        spec = types.get(type_name, {}).get("params", {}).get(param)
        if spec is not None:
            spec["required_live"] = True
            spec["live_note"] = reason
    apply_live_additions(types)
    return types


def main() -> None:
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if source is None or not source.exists():
        sys.exit("usage: gen_action_types.py <path to docs/api/action-types.md>")
    parsed = parse(source.read_text(encoding="utf-8"))
    previous: dict = {}
    verified_at = None
    if OUT.exists():
        existing = json.loads(OUT.read_text(encoding="utf-8"))
        previous = existing.get("types", {})
        verified_at = existing.get("verified_at")
    for name, entry in parsed.items():
        old = previous.get(name, {})
        for key in ("verified", "example"):
            if key in old:
                entry[key] = old[key]
        for param, spec in old.get("params", {}).items():
            if spec.get("required_live") and param in entry["params"]:
                entry["params"][param]["required_live"] = True
    dates = [entry.get("verified", {}).get("checked_at") for entry in parsed.values()]
    verified_at = verified_at or max((date for date in dates if date), default=None)
    payload = {
        "source": "https://docs.webhook.site/api/action-types.html",
        "verified_at": verified_at,
        "types": dict(sorted(parsed.items())),
    }
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT} with {len(parsed)} action types")


if __name__ == "__main__":
    main()
