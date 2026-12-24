"""Custom Actions on a token: the workflow steps webhook.site runs on each request or email."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from models.schemas import ToolResult
from utils import action_types
from utils.http_client import WebhookApiError, WebhookHttpClient
from utils.validation import ValidationError


def _action_payload(
    type: str | None,
    order: int | None,
    parameters: dict[str, Any] | None,
    disabled: bool | None,
    queue: bool | None,
    delay: int | None,
    condition: str | None,
    queue_id: int | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": type,
        "order": order,
        "parameters": parameters,
        "disabled": disabled,
        "queue": queue,
        "delay": delay,
        "condition": condition,
        "queue_id": queue_id,  # Queue Profile to throttle queued runs (verified live)
        "name": name,  # Label shown in the editor; a PUT without it clears it (seen live)
    }
    return {key: value for key, value in payload.items() if value is not None}


def _saved_parameters(action: dict[str, Any]) -> dict[str, Any]:
    """A copy of an action's parameters; the API returns [] instead of {} when there are none."""
    parameters = action.get("parameters")
    return dict(parameters) if isinstance(parameters, dict) else {}


@contextmanager
def _naming_similar_types(type: str) -> Iterator[None]:
    """webhook.site has types the reference lacks, so it decides. When it refuses one of those, name the similar ones."""
    try:
        yield
    except WebhookApiError as exc:
        # A missing parameter or order says nothing against the type.
        known = type in action_types.all_types() or "Missing parameter" in str(exc) or "is required" in str(exc)
        if exc.status_code != 422 or known:
            raise
        raise WebhookApiError(f"{exc}. {action_types.not_in_reference(type)}", exc.status_code, exc.response_body) from exc


async def _saved_actions(client: WebhookHttpClient, webhook_token: str) -> list[dict[str, Any]]:
    """The actions of a URL, in the order they run in."""
    data = await client.get(f"/token/{webhook_token}/actions")
    return data.get("data") or []


def _find(actions: list[dict[str, Any]], action_id: str) -> dict[str, Any]:
    for action in actions:
        if action.get("uuid") == action_id:
            return action
    raise ValidationError(f"No custom action '{action_id}' on this webhook. action='list' shows the ids.")


def _ignored_conditions(actions: list[dict[str, Any]]) -> dict[str, str]:
    """Which actions run even when their condition fails, and why.

    webhook.site stores any uuid as a condition. Unless that is a condition which has decided
    before the action's turn, the action just runs (each case seen live).
    """
    actions = sorted(actions, key=lambda action: (action.get("order") or 0, action["uuid"]))  # as they run (seen live)
    place = {action["uuid"]: number for number, action in enumerate(actions)}
    ignored: dict[str, str] = {}
    skipped: set[str] = set()  # those whose own condition can fail, so that they do not run and decide nothing
    never: set[str] = set()  # those that never run, because their condition ends the run when it matches
    for number, action in enumerate(actions):
        condition = action.get("condition")
        if not condition or action.get("disabled"):
            continue
        gate = actions[place[condition]] if condition in place else None
        if gate is None:
            reason = "is no action of this webhook"
        elif gate["type"] not in ("condition", "conditions"):
            reason = f"is a {gate['type']} action"
        elif gate["disabled"]:
            reason = "is disabled"
        elif place[condition] >= number:
            reason = "needs a lower order than this action"
        elif gate["queue"] and not (action.get("queue") and (action.get("delay") or 0) == (gate["delay"] or 0)):
            reason = "is queued, and only decides for queued actions with the same delay"
        elif broken := action_types.broken_condition(gate["type"], _saved_parameters(gate)):
            reason = f"breaks, because {broken}"
        else:
            # Nothing runs behind a `stop` that matches or a `continue` that fails (seen live, not queued).
            ends = None if gate["queue"] else _saved_parameters(gate).get("action")
            if ends != "continue" and condition not in never:
                skipped.add(action["uuid"])
            if condition not in skipped:
                if ends == "stop":
                    never.add(action["uuid"])
                continue
            reason = "has a condition itself, and decides nothing when that one fails"
        ignored[action["uuid"]] = f"condition {condition} {reason}"
    return ignored


def _require_condition(actions: list[dict[str, Any]], action_id: str) -> None:
    reason = _ignored_conditions(actions).get(action_id)
    if reason:
        raise ValidationError(f"{reason}. This action would run even when the condition fails, so nothing was changed")


def _result(message: str, saved: list[dict[str, Any]], **data: Any) -> ToolResult:
    """A result that also tells which of the now saved actions do not do what they are meant to."""
    unusable = {
        action["uuid"]: reason
        for action in saved
        if not action.get("disabled") and (reason := action_types.unusable(action.get("type", ""), _saved_parameters(action)))
    }
    if unusable:
        message += (
            f". webhook.site cannot use the parameters of {len(unusable)} saved action(s), see unusable_actions. "
            "With most wrong parameters the URL answers every request with a 500 and stores none"
        )
        data["unusable_actions"] = unusable
    ignored = _ignored_conditions(saved)
    if ignored:
        message += f". {len(ignored)} saved action(s) run even when their condition fails, see ignored_conditions"
        data["ignored_conditions"] = ignored
    return ToolResult(success=True, message=message, data=data)


class ActionsService:
    """List, create, update, delete, test and replay Custom Actions."""

    def __init__(self, client: WebhookHttpClient) -> None:
        self._client = client

    async def list(self, webhook_token: str) -> ToolResult:
        actions = await _saved_actions(self._client, webhook_token)
        return _result(f"Retrieved {len(actions)} custom actions", actions, actions=actions)

    async def create(
        self,
        webhook_token: str,
        type: str,
        parameters: dict[str, Any] | None = None,
        order: int | None = None,
        disabled: bool | None = None,
        queue: bool | None = None,
        delay: int | None = None,
        condition: str | None = None,
        queue_id: int | None = None,
        name: str | None = None,
    ) -> ToolResult:
        payload = _action_payload(type, order, parameters or {}, disabled, queue, delay, condition, queue_id, name)
        if condition and order is not None:
            # Among actions of the same order the uuid decides, which nobody knows yet: "" is the first one.
            _require_condition([*await _saved_actions(self._client, webhook_token), {**payload, "uuid": ""}], "")
        with _naming_similar_types(type):
            response = await self._client.post(f"/token/{webhook_token}/actions", json_data=payload)
        action = response.json()
        return ToolResult(
            success=True,
            message=f"Custom action '{type}' created",
            data={"action": action},
        )

    async def update(
        self,
        webhook_token: str,
        action_id: str,
        type: str | None = None,
        parameters: dict[str, Any] | None = None,
        order: int | None = None,
        disabled: bool | None = None,
        queue: bool | None = None,
        delay: int | None = None,
        condition: str | None = None,
        queue_id: int | None = None,
        name: str | None = None,
    ) -> ToolResult:
        # The API replaces the whole action on PUT (a partial body is a 422 and
        # a body without `name` drops the name), so merge the requested changes
        # into the saved action first. That includes the parameters: a PUT with
        # only {"url": ...} erased the method and headers of an http action.
        actions = await _saved_actions(self._client, webhook_token)
        current = _find(actions, action_id)
        merged = _saved_parameters(current)
        if type is None:
            type = current["type"]
        if type != current["type"]:
            merged = {}  # the saved ones belong to the old type
            action_types.validate_action(type, parameters or {})
        merged.update(parameters or {})
        merged = {key: value for key, value in merged.items() if value is not None}  # null removes one
        reason = action_types.unusable(type, merged) if parameters else None  # without new ones a broken action can still be disabled
        if reason:
            given = {key: value for key, value in parameters.items() if value is not None}
            blamed = reason.partition(f"'{type}' needs ")[2].split(" ")[0].split(".")[0]
            if blamed not in parameters and reason != action_types.unusable(type, given):
                reason += ". That was saved before: pass a new value for it as well"
                required = action_types.required_params(action_types.all_types()[type])
                if blamed and blamed not in required and not action_types.unusable(type, {**merged, blamed: None}):
                    reason += ", or null to remove it"
            raise ValidationError(reason)
        payload = _action_payload(
            type,
            order if order is not None else current.get("order"),
            merged,
            disabled if disabled is not None else current.get("disabled"),
            queue if queue is not None else current.get("queue"),
            delay if delay is not None else current.get("delay"),
            condition if condition is not None else current.get("condition"),
            queue_id if queue_id is not None else current.get("queue_id"),
            name if name is not None else current.get("name"),
        )
        changed = [{**current, **payload} if action is current else action for action in actions]
        if condition:
            _require_condition(changed, action_id)
        with _naming_similar_types(type):
            action = await self._client.put(f"/token/{webhook_token}/actions/{action_id}", json_data=payload)
        return _result("Custom action updated", changed, action=action)

    async def delete(self, webhook_token: str, action_id: str) -> ToolResult:
        status = await self._client.delete(f"/token/{webhook_token}/actions/{action_id}")
        try:
            left = await _saved_actions(self._client, webhook_token)
        except WebhookApiError:
            left = []  # the action is deleted all the same
        return _result("Custom action deleted", left, action_id=action_id, status_code=status)

    async def test(
        self,
        webhook_token: str,
        type: str,
        parameters: dict[str, Any] | None = None,
        order: int | None = None,
        request_id: str | None = None,
        action_id: str | None = None,
    ) -> ToolResult:
        """Run an action against a captured request without saving it.

        Not a dry run: the action really runs, and so does every enabled saved action
        of the token (a saved http action sent its request, seen live). With action_id
        the given action takes the place of that saved one.
        """
        params: dict[str, Any] = {}
        if request_id:
            params["request_id"] = request_id
        if action_id:
            # With an unknown one webhook.site runs the saved actions without the given one (seen live).
            _find(await _saved_actions(self._client, webhook_token), action_id)
            params["action_id"] = action_id
        # The test endpoint validates `order` even for a throwaway action.
        payload = _action_payload(type, order if order is not None else 1, parameters or {}, None, None, None, None)
        with _naming_similar_types(type):
            response = await self._client.post(
                f"/token/{webhook_token}/test-action",
                json_data=payload,
                params=params or None,
            )
        result = response.json()
        return ToolResult(
            success=bool(result.get("success", True)),
            message="Custom action test run finished",
            data={"result": result.get("result", result)},
        )

    async def execute(
        self,
        webhook_token: str,
        request_id: str,
        error_notifications: bool = False,
    ) -> ToolResult:
        """Re-run every action of the token against one captured request."""
        response = await self._client.post(
            f"/token/{webhook_token}/request/{request_id}/execute",
            params={"error_notifications": str(error_notifications).lower()},
        )
        result = response.json()
        return ToolResult(
            success=bool(result.get("success", True)),
            message=f"Custom actions executed for request {request_id}",
            data={"request_id": request_id, "result": result.get("result", result)},
        )
