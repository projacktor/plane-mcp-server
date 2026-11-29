"""Refusing arguments the chosen action has no use for.

One flat schema per tool cannot express which action wants what, so an argument
meant for a different action validates cleanly and is then silently dropped. The
observed failure: `workitem count` asked with a project id and a filter under the
wrong parameter name answered for the whole workspace, in the shape of a correct
answer to the question that was asked.

Two halves: the rule, exercised directly, and the middleware through a real
server -- the ordering against schema validation and against the retired-name
transform are FastMCP details, so they are tested rather than assumed.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from plane_mcp.middleware import ValidateActionArguments
from plane_mcp.tools.registry import action_arguments

os.environ.setdefault("PLANE_API_KEY", "test")
os.environ.setdefault("PLANE_WORKSPACE_SLUG", "test")


@pytest.fixture(scope="module")
def defaults(listed_tools):
    """Tool name -> parameter -> the advertised default, for padding detection."""
    return {
        name: {p: prop["default"] for p, prop in (schema.get("properties") or {}).items() if "default" in prop}
        for name, schema in listed_tools.items()
    }


@pytest.fixture(scope="module")
def rejection(defaults):
    """The rejection message for a call, or None when the call is acceptable."""

    def check(tool: str, arguments: dict) -> str | None:
        return ValidateActionArguments().rejection(tool, arguments, defaults.get(tool, {}))

    return check


@pytest.fixture(scope="module")
def listed_tools():
    """Tool name -> the input schema the client actually sees."""
    from fastmcp import FastMCP

    from plane_mcp.tools import register_tools

    mcp = FastMCP("test")
    register_tools(mcp, legacy_names=False)
    tools = asyncio.new_event_loop().run_until_complete(mcp.list_tools())
    return {tool.name: tool.parameters for tool in tools}


# --- the rule ----------------------------------------------------------------


def test_an_argument_the_action_does_not_take_is_named(rejection):
    message = rejection("workitem", {"action": "count", "query": "urgent"})
    assert message and "does not take: query" in message


def test_the_rejection_lists_what_the_action_does_take(rejection):
    """A refusal that does not say what to send instead just costs another turn."""
    message = rejection("workitem", {"action": "count", "query": "urgent"})
    for accepted in action_arguments()["workitem"]["count"]:
        assert accepted in message


def test_every_stray_argument_is_named_at_once(rejection):
    """Naming one at a time would cost a round trip per mistake."""
    message = rejection("workitem", {"action": "count", "query": "x", "name": "y"})
    assert message and "name, query" in message


def test_an_accepted_argument_passes(rejection):
    assert rejection("workitem", {"action": "count", "pql": 'priority = "urgent"'}) is None


def test_project_id_is_accepted_on_count(rejection):
    """count scopes to a project, so the parameter that surfaced the bug is now valid."""
    assert rejection("workitem", {"action": "count", "project_id": "p"}) is None


def test_a_value_equal_to_the_advertised_default_is_padding_and_is_allowed(rejection):
    """Some clients pad a request with every parameter; the padding chose nothing."""
    assert rejection("workitem", {"action": "count", "query": ""}) is None


@pytest.mark.parametrize(
    ("param", "value"), [("query", None), ("name", False), ("state_id", 0)], ids=["none", "bool", "int"]
)
def test_an_explicit_value_that_is_not_the_default_is_a_choice_and_is_refused(rejection, param, value):
    """False, 0 and null stop being amnesty the moment they differ from the default:
    `state_id=0` was a deliberate answer, so silence about it is a lie."""
    message = rejection("workitem", {"action": "count", param: value})
    assert message and f"does not take: {param}" in message


def test_an_explicit_false_on_a_none_default_is_refused(rejection):
    """`default: false` reads as a decision, not as 'left alone'."""
    message = rejection("state", {"action": "list", "default": False})
    assert message and "does not take: default" in message


def test_an_obvious_near_miss_names_the_accepted_parameter(rejection):
    """`state_id` on update costs a round trip to discover without a hint."""
    message = rejection("workitem", {"action": "update", "project_id": "p", "workitem_id": "w", "state_id": "s"})
    assert message and "'state_id' -> 'state'" in message


def test_a_distant_stray_gets_no_guess(rejection):
    """A hint with two candidates is a coin flip dressed up as advice."""
    message = rejection("workitem", {"action": "count", "xyzzy": "1"})
    assert message and "Did you mean" not in message


def test_action_itself_is_never_stray(rejection):
    assert rejection("workitem", {"action": "count"}) is None


def test_a_call_that_chose_no_action_is_told_which_actions_exist(rejection):
    """The observed failure: three of one weak model's six errored calls omitted
    `action`, and Pydantic's missing_argument answer names the parameter without
    naming a single permitted value -- so the turn buys nothing."""
    message = rejection("project", {"project_id": "p"})
    assert message and "requires an action" in message
    for action in action_arguments()["project"]:
        assert action in message, f"{action} missing from the refusal"


def test_every_resource_names_its_actions_when_none_is_chosen(rejection):
    """A resource left out would answer the one question the caller has with silence."""
    for tool, actions in action_arguments().items():
        if len(actions) == 1:
            continue
        message = rejection(tool, {})
        assert message, f"{tool} refused a call with no action without saying why"
        for action in actions:
            assert action in message, f"{tool} omitted {action}"


def test_a_single_operation_tool_takes_no_action_parameter(rejection):
    """get_pql_reference is the only single-operation tool: its schema omits
    action, so demanding one leaves no valid call form. Its arguments are
    still checked against its only action."""
    assert rejection("get_pql_reference", {}) is None
    assert rejection("get_pql_reference", {"detail": "brief"}) is None
    message = rejection("get_pql_reference", {"bogus": 1})
    assert message and "does not take: bogus" in message


def test_a_call_with_no_action_on_an_unknown_tool_is_left_to_the_server(rejection):
    """The missing-action check must not claim tools this server does not own."""
    assert rejection("not_a_tool", {}) is None


def test_an_unknown_action_is_left_to_the_schema(rejection):
    """The Literal reports the permitted set; a second opinion here would only muddle it."""
    assert rejection("workitem", {"action": "cout", "query": "x"}) is None


def test_an_unknown_tool_is_left_to_the_server(rejection):
    assert rejection("not_a_tool", {"action": "count", "query": "x"}) is None


def test_a_retired_name_is_not_checked(rejection):
    """It arrives with no action and under its own parameter spelling."""
    assert rejection("retrieve_work_item", {"work_item_id": "w"}) is None


def test_every_action_of_every_resource_accepts_its_own_declaration(rejection):
    """Whatever an action declares must pass -- a table that rejects it is inverted."""
    for tool, actions in action_arguments().items():
        for action, accepted in actions.items():
            arguments = {"action": action, **dict.fromkeys(accepted, "x")}
            assert rejection(tool, arguments) is None, f"{tool} {action} rejected its own parameters"


# --- a default the client echoes back is not a choice ------------------------


def test_a_call_padded_with_the_schema_defaults_is_never_refused(rejection, listed_tools):
    """Reported by a customer: `workitem.archive` shipped with `default: true`, so a
    client that fills every parameter from the schema sent it on `list`, `count`,
    `search` and `retrieve_by_identifier` alike -- and each refused the call. Every
    action of every tool must survive being padded out with its own advertised
    defaults, because that padding chose nothing."""
    for name, schema in listed_tools.items():
        padding = {
            param: prop["default"]
            for param, prop in (schema.get("properties") or {}).items()
            if param != "action" and "default" in prop
        }
        for action in action_arguments()[name]:
            arguments = {"action": action, **padding} if "action" in schema["properties"] else dict(padding)
            assert rejection(name, arguments) is None, f"{name}.{action} refused its own defaults"


# --- the middleware, through a real server -----------------------------------


def _call(tool: str, arguments: dict) -> str:
    """Call `tool` on a real server and return the text the caller receives."""
    from fastmcp import Client

    import plane_mcp.server as server_module

    async def run():
        async with Client(server_module.get_stdio_mcp()) as client:
            result = await client.call_tool(tool, arguments)
            return str(result.content[0].text if result.content else "")

    try:
        return asyncio.new_event_loop().run_until_complete(run())
    except Exception as exc:  # noqa: BLE001 - the error text is the assertion
        return str(exc)


def test_a_stray_argument_never_reaches_plane():
    """The 403 the credentials would earn is the proof a call got through."""
    answer = _call("workitem", {"action": "count", "project_id": "p", "query": "urgent"})
    assert "does not take: query" in answer
    assert "403" not in answer


def test_a_call_with_no_action_never_reaches_plane():
    """The refusal has to replace the schema error, not arrive after a wasted call."""
    answer = _call("workitem", {"project_id": "p"})
    assert "requires an action" in answer
    assert "403" not in answer


def test_a_clean_call_is_not_blocked():
    answer = _call("workitem", {"action": "count", "project_id": "p", "pql": 'priority = "urgent"'})
    assert "does not take" not in answer
    assert "403" in answer, "the call did not reach Plane"


def test_a_retired_name_still_works():
    """169 aliases arrive under retired spellings; checking them would break every one."""
    answer = _call("retrieve_work_item", {"project_id": "p", "work_item_id": "w"})
    assert "does not take" not in answer


def test_every_transport_gets_the_check():
    """A transport left behind would validate on stdio and silently drop on HTTP."""
    import plane_mcp.server as server_module

    for factory in (server_module.get_stdio_mcp, server_module.get_header_mcp):
        stack = [type(m).__name__ for m in factory().middleware]
        assert "ValidateActionArguments" in stack, f"{factory.__name__} is missing the check"


# --- refusals are tool errors on the wire ------------------------------------


@pytest.mark.anyio
async def test_a_stray_rejection_is_an_mcp_error_not_a_text_answer():
    """isError absent means success to a programmatic caller; a refusal must not read as one."""
    from fastmcp import Client

    import plane_mcp.server as server_module

    async with Client(server_module.get_stdio_mcp()) as client:
        result = await client.call_tool_mcp("workitem", {"action": "count", "project_id": "p", "query": "urgent"})
        assert result.isError is True
        assert "does not take: query" in result.content[0].text


@pytest.mark.anyio
async def test_a_missing_action_rejection_is_an_mcp_error_not_a_text_answer():
    from fastmcp import Client

    import plane_mcp.server as server_module

    async with Client(server_module.get_stdio_mcp()) as client:
        result = await client.call_tool_mcp("workitem", {"project_id": "p"})
        assert result.isError is True
        assert "requires an action" in result.content[0].text
