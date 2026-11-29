"""Refusing arguments the chosen action has no use for.

One flat schema per tool cannot express which action wants what, so an argument
meant for a different action validates cleanly and is then silently dropped. The
observed failure: `workitem count` asked with a project id and a filter under the
wrong parameter name answered for the whole workspace, in the shape of a correct
answer to the question that was asked.

Two halves: the rule, exercised directly, and the middleware through a real
server -- the ordering against schema validation and against the retired-name
transform are FastMCP details, so they are tested rather than assumed.

A retired tool name is not exempt. It resolves to one canonical tool and one
pre-bound action, so its call is judged by that action's rules under the
parameter spellings that name shipped with -- and a supplied `action` cannot
retarget it.
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import MagicMock, patch

import pytest

from plane_mcp.middleware import ValidateActionArguments
from plane_mcp.tools.registry import action_arguments

os.environ.setdefault("PLANE_API_KEY", "test")
os.environ.setdefault("PLANE_WORKSPACE_SLUG", "test")


@pytest.fixture(scope="module")
def defaults(listed_tools):
    """Tool name -> parameter -> the advertised default, for padding detection.

    A retired name resolves to the derived surface its caller sees, so its
    defaults are read from that surface too, under the spellings it ships.
    """
    from fastmcp import FastMCP

    from plane_mcp.tools import register_tools
    from plane_mcp.tools.registry import alias_table

    def advertised(schema: dict) -> dict:
        return {p: prop["default"] for p, prop in (schema.get("properties") or {}).items() if "default" in prop}

    out = {name: advertised(schema) for name, schema in listed_tools.items()}
    mcp = FastMCP("test")
    register_tools(mcp)
    loop = asyncio.new_event_loop()
    for legacy in alias_table():
        tool = loop.run_until_complete(mcp.get_tool(legacy))
        if tool is not None:
            out[legacy] = advertised(tool.parameters or {})
    return out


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


# --- a retired name is validated as the operation its name fixes -------------


def test_a_retired_name_is_checked_but_its_own_spellings_pass(rejection):
    """A retired name resolves to one canonical tool and one pre-bound action,
    and its parameters arrive under the spelling that name shipped with --
    `retrieve_work_item` takes `work_item_id` and always has."""
    assert rejection("retrieve_work_item", {"work_item_id": "w"}) is None
    message = rejection("retrieve_work_item", {"work_item_id": "w", "pql": "x"})
    assert message and "does not take: pql" in message


def test_a_retired_name_refuses_a_stray_even_mixed_with_a_valid_edit(rejection):
    """The reproducer: `update_work_item(name='new', pql='ignored')` ran an SDK
    update and dropped `pql` on the floor -- an edit half-applied reads to the
    caller as a successful edit."""
    message = rejection("update_work_item", {"project_id": "p", "work_item_id": "w", "name": "new", "pql": "ignored"})
    assert message and "does not take: pql" in message


def test_a_retired_name_never_silently_corrects_a_misspelling(rejection):
    """`state_id` is the near-miss of `state`, but repairing it would apply an
    edit the caller never described. It is named, hinted, and refused."""
    message = rejection("update_work_item", {"project_id": "p", "work_item_id": "w", "state_id": "s", "name": "new"})
    assert message and "does not take: state_id" in message
    assert message and "'state_id' -> 'state'" in message


def test_a_retired_name_never_silently_switches_to_the_canonical_spelling(rejection):
    """The retired surface ships `work_item_id`; `workitem_id` on it is a stray
    like any other -- dispatch would refuse it, so validation must not wave it
    through and let it fail later with a TypeError."""
    message = rejection("update_work_item", {"project_id": "p", "workitem_id": "w", "name": "new"})
    assert message and "does not take: workitem_id" in message
    assert message and "'workitem_id' -> 'work_item_id'" in message


def test_a_supplied_action_cannot_retarget_a_retired_name(rejection):
    """`pql` is legal for list, but `update_work_item` runs update -- a supplied
    action must not borrow another action's rules, or its operation."""
    message = rejection("update_work_item", {"action": "list", "project_id": "p", "work_item_id": "w", "pql": "x"})
    assert message and "'update'" in message
    assert message and "does not take: action" in message


def test_a_retired_name_takes_no_action_argument(rejection):
    """The name already chose. An `action` echoed on it is a field of no action,
    and dropping it silently would answer a question the caller did not ask."""
    message = rejection("update_work_item", {"action": "update", "project_id": "p", "work_item_id": "w", "state": "s"})
    assert message and "does not take: action" in message


def test_a_retired_name_call_padded_with_advertised_defaults_is_not_refused(rejection):
    """The padding amnesty travels with the surface: the derived schema's
    defaults were filled in for the caller, not chosen by it."""
    assert rejection("retrieve_work_item", {"work_item_id": "w", "pql": ""}) is None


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
    """169 aliases arrive under retired spellings; a valid one must survive the
    check and reach Plane."""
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


# --- a retired name, through a real server -----------------------------------


async def _call_retired(tool: str, arguments: dict):
    """Call `tool` on a real server with a mocked SDK; return (result, sdk)."""
    from fastmcp import Client

    import plane_mcp.server as server_module

    sdk = MagicMock()
    with patch("plane_mcp.tools.workitem.get_plane_client_context", return_value=(sdk, "test-ws")):
        async with Client(server_module.get_stdio_mcp()) as client:
            result = await client.call_tool_mcp(tool, arguments)
    return result, sdk


@pytest.mark.anyio
async def test_a_retired_name_with_a_stray_field_is_an_error_and_never_reaches_the_sdk():
    """The reproducer, end to end. Before the fix this answered isError=false
    with one SDK update -- `pql` silently dropped beside a valid edit."""
    result, sdk = await _call_retired(
        "update_work_item", {"project_id": "p", "work_item_id": "w", "name": "new", "pql": "ignored"}
    )
    assert result.isError is True
    assert "does not take: pql" in result.content[0].text
    assert sdk.work_items.update.call_count == 0


@pytest.mark.anyio
async def test_a_retired_name_with_a_misspelled_field_is_hinted_and_never_reaches_the_sdk():
    """Before the fix this died in the tool with a TypeError naming nothing to
    send instead. The hint costs nothing and saves a round trip."""
    result, sdk = await _call_retired(
        "update_work_item", {"project_id": "p", "work_item_id": "w", "state_id": "s", "name": "new"}
    )
    assert result.isError is True
    text = result.content[0].text
    assert "does not take: state_id" in text
    assert "'state_id' -> 'state'" in text
    assert sdk.work_items.update.call_count == 0


@pytest.mark.anyio
async def test_a_valid_retired_call_dispatches_exactly_one_sdk_update():
    """The compatibility half: the retired spelling and the pre-bound action
    must still reach the SDK, and with exactly one update call."""
    result, sdk = await _call_retired("update_work_item", {"project_id": "p", "work_item_id": "w", "state": "s"})
    assert not result.isError
    assert sdk.work_items.update.call_count == 1
    assert sdk.work_items.update.call_args.kwargs["work_item_id"] == "w"
    assert sdk.work_items.update.call_args.kwargs["data"].state == "s"


@pytest.mark.anyio
async def test_a_supplied_action_on_a_retired_name_never_reaches_the_sdk():
    """A supplied action must not retarget the name: `update_work_item` runs
    update, so a delete asked for through it is refused, not silently re-routed
    and not silently performed as something else."""
    result, sdk = await _call_retired("update_work_item", {"project_id": "p", "work_item_id": "w", "action": "delete"})
    assert result.isError is True
    assert "does not take: action" in result.content[0].text
    assert sdk.work_items.delete.call_count == 0
    assert sdk.work_items.update.call_count == 0
