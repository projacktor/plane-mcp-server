"""Custom FastMCP middleware for the Plane MCP Server."""

from __future__ import annotations

from collections.abc import Collection
from difflib import SequenceMatcher
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.middleware.logging import StructuredLoggingMiddleware
from fastmcp.utilities.logging import get_logger

from plane_mcp.coercion import coerce_arguments
from plane_mcp.tools.legacy import retired_parameter_name
from plane_mcp.tools.registry import action_arguments, alias_table

logger = get_logger(__name__)

# A parameter absent from the advertised schema has no default to compare against,
# so any explicitly sent value for it is a choice.
_UNSET = object()


def missing_action_error(tool: str, actions: Collection[str]) -> str:
    """Error naming the actions `tool` offers, for a call that chose none."""
    return f"Error: {tool} requires an action. It takes: {', '.join(sorted(actions))}."


def bound_action_error(name: str, action: str) -> str:
    """Error for a call that sent `action` to a name whose operation is already fixed.

    The name chose the operation. A supplied `action` must not retarget it, and
    dropping it silently would answer a question the caller did not ask.
    """
    return f"Error: {name} runs the '{action}' action; it does not take: action. The tool name fixes the operation."


def _unambiguous_match(name: str, accepted: Collection[str]) -> str | None:
    """The one accepted name a stray clearly meant, or None when suggesting is a guess.

    Two candidates within a tenth of each other are a coin flip, not advice.
    """
    scored = sorted(
        ((SequenceMatcher(None, name, candidate).ratio(), candidate) for candidate in accepted),
        reverse=True,
    )
    if not scored:
        return None
    (best_ratio, best), *rest = scored
    if best_ratio < 0.6:
        return None
    if rest and best_ratio - rest[0][0] < 0.1:
        return None
    return best


def stray_argument_error(action: str, arguments: dict, accepted: Collection[str], defaults: dict) -> str | None:
    """Error naming the arguments `action` does not take, or None when all are valid.

    Only keys the client actually sent are checked, and each of them counts
    whatever its value: an explicit false, 0 or null is a choice, not silence.
    The one amnesty is padding -- a value equal to the parameter's advertised
    schema default was filled in for the caller, not chosen by it, because some
    clients send every parameter on every call (a customer report).
    """
    stray = sorted(
        n for n, value in arguments.items() if n != "action" and n not in accepted and value != defaults.get(n, _UNSET)
    )
    if not stray:
        return None
    takes = ", ".join(sorted(accepted)) or "nothing else"
    message = f"Error: action '{action}' does not take: {', '.join(stray)}. It takes: {takes}."
    hints = [f"'{name}' -> '{match}'" for name in stray if (match := _unambiguous_match(name, accepted))]
    if hints:
        message += f" Did you mean: {', '.join(hints)}?"
    return message


class ValidateActionArguments(Middleware):
    """Refuse a call whose action is absent, or whose arguments that action has no use for.

    A refusal is an MCP tool error (`isError: true`), not a text result: a
    caller checking success programmatically must see the failure as a failure.

    A retired tool name is not exempt. It normalizes to the canonical tool and
    pre-bound action its name fixes -- a supplied `action` cannot retarget it --
    and to the parameter spellings that name shipped with, and is then judged
    like any other call.
    """

    def __init__(self) -> None:
        self._accepted = action_arguments()
        self._aliases = alias_table()
        self._defaults: dict[str, dict[str, Any]] = {}

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        arguments = getattr(context.message, "arguments", None)
        if isinstance(arguments, dict):
            defaults = await self._advertised_defaults(context)
            if defaults is not None and (message := self.rejection(context.message.name, arguments, defaults)):
                logger.warning("Plane MCP: %s", message)
                raise ToolError(message)
        return await call_next(context)

    def rejection(self, tool: str, arguments: dict, defaults: dict | None = None) -> str | None:
        """The message refusing this call, or None to let it through."""
        defaults = defaults if defaults is not None else {}
        if alias := self._aliases.get(tool):
            return self._retired_rejection(tool, alias, arguments, defaults)
        by_action = self._accepted.get(tool)
        if by_action is None:
            # Not ours at all. Not our business.
            return None
        if "action" not in arguments:
            if len(by_action) == 1:
                # A single-operation tool takes no action parameter (its schema
                # omits it), so there is nothing to choose: validate the
                # arguments against its only action instead of demanding one.
                ((action, accepted),) = by_action.items()
                return stray_argument_error(action, arguments, accepted, defaults)
            # Pydantic names the parameter but not one permitted value, so a caller
            # that omitted the choice learns nothing it did not already know.
            return missing_action_error(tool, by_action)
        action = arguments["action"]
        if action not in by_action:
            # A present-but-wrong action is left alone: the Literal already reports
            # the permitted set, and a second opinion here would only muddle it.
            return None
        return stray_argument_error(action, arguments, by_action[action], defaults)

    def _retired_rejection(self, name: str, alias: tuple[str, str], arguments: dict, defaults: dict) -> str | None:
        """Refuse a call on a retired name, judged by the operation its name fixes.

        Normalized before validation: the name resolves to its canonical tool
        and pre-bound action -- a supplied `action` does not retarget it -- and
        its arguments are checked in the parameter spellings the retired tool
        shipped with, the surface the caller sees and dispatch enforces. A
        misspelling is hinted, never repaired, exactly as on a canonical call.
        """
        if "action" in arguments:
            return bound_action_error(name, alias[1])
        resource, bound = alias
        accepted = (self._accepted.get(resource) or {}).get(bound)
        if accepted is None:
            return None
        surface = {retired_parameter_name(field) for field in accepted}
        return stray_argument_error(bound, arguments, surface, defaults)

    async def _advertised_defaults(self, context: MiddlewareContext) -> dict[str, Any] | None:
        """Parameter -> advertised default, for padding detection; None when unknown.

        Without the schema the two cannot be told apart, so a failed lookup
        suspends the check for that call rather than guessing. Results are
        cached per tool name; schemas are static once tools are registered.
        """
        name = getattr(context.message, "name", "")
        if name in self._defaults:
            return self._defaults[name]
        server = getattr(context.fastmcp_context, "fastmcp", None)
        if server is None:
            return None
        try:
            tool = await server.get_tool(name)
            parameters = getattr(tool, "parameters", None) or {}
        except Exception:  # noqa: BLE001 - an unresolvable name is call_next's problem
            return None
        defaults = {
            param: prop["default"] for param, prop in (parameters.get("properties") or {}).items() if "default" in prop
        }
        self._defaults[name] = defaults
        return defaults


class CoerceArguments(Middleware):
    """Repair arguments a client encoded as strings, before they are validated."""

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        arguments = getattr(context.message, "arguments", None)
        if not arguments:
            return await call_next(context)

        schema = await self._schema(context)
        if schema is None:
            return await call_next(context)

        try:
            repaired, touched = coerce_arguments(arguments, schema)
        except Exception:  # noqa: BLE001 - never break a call that would have worked
            logger.exception("Plane MCP: argument coercion failed for %s; passing through", context.message.name)
            return await call_next(context)

        if touched:
            logger.warning(
                "Plane MCP: %s sent %s as string(s); decoded before validation",
                context.message.name,
                ", ".join(sorted(touched)),
            )
            context.message.arguments = repaired
        return await call_next(context)

    @staticmethod
    async def _schema(context: MiddlewareContext) -> dict | None:
        """The called tool's input schema, or None if it cannot be resolved.

        A retired tool name resolves through the alias transform here, so it is
        repaired against the schema the caller actually sees.
        """
        server = getattr(context.fastmcp_context, "fastmcp", None)
        if server is None:
            return None
        try:
            tool = await server.get_tool(context.message.name)
        except Exception:  # noqa: BLE001 - an unknown tool is call_next's error to raise
            return None
        return getattr(tool, "parameters", None)


class PlaneLoggingMiddleware(StructuredLoggingMiddleware):
    """StructuredLoggingMiddleware that records which operation ran, not just which tool.

    A dispatch tool's name is not its operation -- `workitem` covers 23 of them -- so
    `resource` and `action` are recorded beside it, resolved through the alias table for
    a retired name, which carries no `action` of its own. `resource` + `action` then
    names one operation however it was reached, and `tool != resource` is exactly the
    set of calls still arriving on a retired name.

    `tool` keeps its previous meaning -- the name the caller used -- so dashboards built
    on it keep counting the same thing. The two additions are additive, and they are on
    the start record as well, which previously carried neither.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Built once; per record this is a dict lookup.
        self._aliases = alias_table()

    def _operation(self, context: MiddlewareContext) -> dict[str, str]:
        """What the caller called, and which operation that is."""
        if context.method != "tools/call":
            return {}
        name = getattr(context.message, "name", "unknown")
        if alias := self._aliases.get(name):
            resource, action = alias
        else:
            resource = name
            action = (getattr(context.message, "arguments", None) or {}).get("action")
        fields = {"tool": name, "resource": resource}
        if action:
            fields["action"] = action
        return fields

    def _create_before_message(self, context: MiddlewareContext, *args: Any, **kwargs: Any) -> dict:
        return super()._create_before_message(context, *args, **kwargs) | self._operation(context)

    def _create_after_message(self, context: MiddlewareContext, start_time: float) -> dict:
        return super()._create_after_message(context, start_time) | self._operation(context)

    def _create_error_message(self, context: MiddlewareContext, start_time: float, error: Exception) -> dict:
        return super()._create_error_message(context, start_time, error) | self._operation(context)
