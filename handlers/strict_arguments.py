"""An MCPServer that refuses arguments a tool does not have.

The SDK drops unknown arguments without a word, so the call runs with less than the
caller asked for: ``delete_all_requests(request_type="email")`` cleared the whole
inbox and reported success while that tool had no ``request_type``.
"""

from __future__ import annotations

import difflib
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from models.app_context import AppContext

# Added by the client itself, not by whoever asked for the call, so there is nothing
# to report back: Cursor fills in random_string for tools without parameters, and
# n8n's AI Agent merges the other four into every MCP tool call.
CLIENT_ADDED = frozenset({"random_string", "sessionId", "action", "chatInput", "toolCallId"})


class StrictArgumentsServer(MCPServer[AppContext]):
    """Every client call goes through ``call_tool``, so the check covers all tools."""

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context[AppContext, Any] | None = None) -> Any:
        for tool in await self.list_tools():
            if tool.name == name:
                accepted = list(tool.input_schema.get("properties", {}))
                unknown = [key for key in arguments if key not in accepted and key not in CLIENT_ADDED]
                if unknown:
                    raise ToolError(_refusal(name, unknown, accepted))
        return await super().call_tool(name, arguments, context)


def _refusal(name: str, unknown: list[str], accepted: list[str]) -> str:
    named = []
    for key in unknown:
        close = difflib.get_close_matches(key, accepted, n=1)
        named.append(f"'{key}'" + (f" (did you mean '{close[0]}'?)" if close else ""))
    return (
        f"{name} was not run: it has no argument {', '.join(named)}. "
        f"Its arguments: {', '.join(accepted) or 'none'}."
    )
