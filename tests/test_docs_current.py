"""Docs must match the code: the generated reference, the README tool tables and the badge are current."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def _tool_names() -> set[str]:
    import server

    return {tool.name for tool in asyncio.run(server.mcp.list_tools())}


def test_generated_tool_reference_and_readme_tables_are_current() -> None:
    import gen_tool_docs

    reference, block = asyncio.run(gen_tool_docs.build())
    assert gen_tool_docs.OUT.exists(), "run python scripts/gen_tool_docs.py"
    assert gen_tool_docs.OUT.read_text(encoding="utf-8") == reference, "docs/TOOLS.md is stale; run scripts/gen_tool_docs.py"
    readme = gen_tool_docs.README.read_text(encoding="utf-8")
    assert gen_tool_docs.splice_readme(readme, block) == readme, "README tool tables are stale; run scripts/gen_tool_docs.py"


def test_every_row_of_the_tool_reference_has_its_four_cells() -> None:
    """`one` | `all` in a cell ended it: Required and Default then showed other values."""
    import gen_tool_docs

    rows = [line for line in gen_tool_docs.OUT.read_text(encoding="utf-8").splitlines() if line.startswith("| ")]
    assert len(rows) > 200 and [row for row in rows if len(re.findall(r"(?<!\\)\|", row)) != 5] == []


def test_the_wheel_has_everything_the_server_imports() -> None:
    import server  # noqa: F401

    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    included = set(json.loads(re.search(r"^only-include = (\[.*\])$", project, re.MULTILINE)[1]))
    files = [Path(module.__file__) for module in list(sys.modules.values()) if getattr(module, "__file__", None)]
    ours = {file.relative_to(ROOT).parts for file in files if file.is_relative_to(ROOT)}
    needed = {parts[0] for parts in ours if "site-packages" not in parts} - {"tests"}
    assert {"server.py", "handlers", "models", "services", "utils"} <= needed <= included
    assert all((ROOT / name).exists() for name in included)


def test_readme_tool_tables_name_every_tool_and_the_badge_count_is_right() -> None:
    import gen_tool_docs

    readme = gen_tool_docs.README.read_text(encoding="utf-8")
    block = readme.split(gen_tool_docs.README_START, 1)[1].split(gen_tool_docs.README_END, 1)[0]
    documented = set(re.findall(r"^\| `([a-z_]+)`", block, re.MULTILINE))
    assert documented == _tool_names()
    badge = re.search(r"MCP-(\d+)%20tools", readme)
    assert badge and int(badge.group(1)) == len(_tool_names())


def _unknown_fields(example: Any, real: Any, path: str = "") -> list[str]:
    if not isinstance(example, dict):
        return []
    if not isinstance(real, dict):
        return [path]
    return [name for key in example for name in ([f"{path}.{key}"] if key not in real else _unknown_fields(example[key], real[key], f"{path}.{key}"))]


def test_readme_examples_have_the_fields_of_recorded_results() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    calls = json.loads((ROOT / "tests" / "recordings" / "live" / "tools.json").read_text(encoding="utf-8"))["calls"]
    examples = re.findall(r"// Response from (\w+).*?\n(\{.*?\n\})\n```", readme, re.DOTALL)
    assert {tool for tool, _ in examples} == {"create_webhook", "wait_for_email", "generate_oob_payloads"}
    for tool, example in examples:
        recorded = next(call["result"] for call in calls if call["tool"] == tool and call["result"]["success"])
        assert _unknown_fields(json.loads(example), recorded) == [], tool


def test_docs_pages_exist_and_are_linked() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for page in ("docs/TOOLS.md", "docs/webhook-site-notes.md", "docs/testing.md", "docs/releasing.md"):
        assert (ROOT / page).exists(), page
        assert page in readme, f"README does not link {page}"
