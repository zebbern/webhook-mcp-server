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

# Some clients add arguments of their own, which the caller cannot leave out: Cursor fills
# in random_string for tools without parameters, and Gemini CLI offers the model
# wait_for_previous on every tool and sends it along (still in 0.74, December 2026).
# A leading underscore marks bookkeeping such as _meta; no tool here has such a name.
CLIENT_ADDED = frozenset({"random_string", "wait_for_previous"})
# n8n before 2.5 (January 2026) merges its whole workflow item into the arguments, next to
# this id: sessionId, action and chatInput from a chat, anything at all from other triggers.
N8N_CALL_ID = "toolCallId"
N8N_CHAT = frozenset({N8N_CALL_ID, "sessionId", "action", "chatInput"})


class StrictArgumentsServer(MCPServer[AppContext]):
    """Every client call goes through ``call_tool``, so the check covers all tools."""

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context[AppContext, Any] | None = None) -> Any:
        for tool in await self.list_tools():
            if tool.name == name:
                accepted = list(tool.input_schema.get("properties", {}))
                unknown = _unknown(name, arguments, accepted)
                if unknown:
                    raise ToolError(_refusal(name, unknown, accepted))
                # The SDK reads the text null as "not given". For a filter that means: delete everything.
                null = [key for key in accepted if str(arguments.get(key)).strip() == "null"]
                if name == "delete_all_requests" and null:
                    raise ToolError(f"{name} was not run: {null[0]} is the text null. Leave it out to delete everything.")
        return await super().call_tool(name, arguments, context)


def _unknown(name: str, arguments: dict[str, Any], accepted: list[str]) -> list[str]:
    """The arguments the caller got wrong: not the tool's, and not added by the client."""
    unknown = [key for key in arguments if key not in accepted and key not in CLIENT_ADDED]
    from_n8n = N8N_CALL_ID in arguments
    if name == "delete_all_requests":
        # Any other name may have been meant as the filter, and what is deleted is gone.
        return [key for key in unknown if not (from_n8n and key in N8N_CHAT)]
    return [] if from_n8n else [key for key in unknown if not key.startswith("_")]


def _refusal(name: str, unknown: list[str], accepted: list[str]) -> str:
    named = []
    for key in unknown:
        close = difflib.get_close_matches(key, accepted, n=1)
        named.append(f"'{key}'" + (f" (did you mean '{close[0]}'?)" if close else ""))
    return (
        f"{name} was not run: it has no argument {', '.join(named)}. "
        f"Its arguments: {', '.join(accepted) or 'none'}."
    )
