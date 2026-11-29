"""Reading states of a workspace whose groups the cloud SDK does not know.

The fork under test adds `hold`; the SDK pins `group` to the cloud `GroupEnum`
Literal, so before the fix a single `hold` state made every `state list` and
`retrieve` of that project a validation error. Reads now fall back to a
tolerant parse; the write contract is untouched.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from plane.models.states import PaginatedStateResponse, State
from pydantic import ValidationError

from plane_mcp.tools.state import TolerantState, TolerantStatePage, register

HOLD_STATE = {
    "id": "hold-state-id",
    "name": "Hold",
    "color": "#F59E0B",
    "group": "hold",
    "sequence": 15000.0,
    "default": False,
}

BACKLOG_STATE = {
    "id": "backlog-state-id",
    "name": "Backlog",
    "color": "#60646C",
    "group": "backlog",
    "sequence": 10000.0,
    "default": True,
}

PAGE = {
    "grouped_by": None,
    "sub_grouped_by": None,
    "total_count": 1,
    "next_cursor": "1:1:0",
    "prev_cursor": "1:-1:1",
    "next_page_results": False,
    "prev_page_results": False,
    "count": 1,
    "total_pages": 1,
    "total_results": 1,
    "extra_stats": None,
    "results": [HOLD_STATE],
}

PROJECT_ID = "00000000-0000-0000-0000-000000000001"

pytestmark = pytest.mark.anyio


def _sdk_refusal_for(raw: dict) -> ValidationError:
    """The genuine error the SDK raises for a group its Literal does not know."""
    try:
        PaginatedStateResponse.model_validate(raw)
    except ValidationError as exc:
        return exc
    raise AssertionError("the SDK parsed a group its Literal is supposed to refuse")


def _sdk_state_refusal(raw: dict) -> ValidationError:
    try:
        State.model_validate(raw)
    except ValidationError as exc:
        return exc
    raise AssertionError("the SDK parsed a group its Literal is supposed to refuse")


@pytest.fixture
def fork_client():
    """A Plane client whose project-state reads hit the SDK's Literal wall."""
    client = MagicMock()
    client.states.list.side_effect = _sdk_refusal_for(PAGE)
    client.states.retrieve.side_effect = _sdk_state_refusal(HOLD_STATE)
    client.states._get.return_value = dict(PAGE)
    client.workspace_states.list.side_effect = _sdk_refusal_for(PAGE)
    client.workspace_states.retrieve.side_effect = _sdk_state_refusal(HOLD_STATE)
    client.workspace_states._get.return_value = dict(PAGE)
    return client


def _payload(result):
    """The dict the tool returned, unwrapped from MCP's structured-content envelope."""
    payload = result.structured_content if result.structured_content is not None else result.data
    if isinstance(payload, dict) and set(payload) == {"result"}:
        payload = payload["result"]
    return payload


async def _call(fork_client: MagicMock, arguments: dict):

    server = FastMCP("test")
    register(server)
    with patch("plane_mcp.tools.state.get_plane_client_context", return_value=(fork_client, "acme")):
        async with Client(server) as client:
            return await client.call_tool("state", arguments)


# --- the premise: the SDK itself refuses an unknown group ---------------------


def test_the_sdk_refuses_a_hold_page():
    with pytest.raises(ValidationError) as exc_info:
        PaginatedStateResponse.model_validate(PAGE)
    assert "hold" in str(exc_info.value)


# --- tolerant reads ------------------------------------------------------------


async def test_list_survives_an_unknown_group(fork_client):
    result = await _call(fork_client, {"action": "list", "project_id": PROJECT_ID})
    assert result.is_error is False
    page = _payload(result)
    assert page["results"][0]["group"] == "hold"
    assert page["next_cursor"] == PAGE["next_cursor"], "the envelope must survive the fallback"


async def test_the_fallback_reads_the_same_endpoint_the_sdk_would(fork_client):
    await _call(fork_client, {"action": "list", "project_id": PROJECT_ID})
    fork_client.states._get.assert_called_once_with(
        f"acme/projects/{PROJECT_ID}/states", params=fork_client.states._get.call_args.kwargs["params"]
    )


async def test_retrieve_survives_an_unknown_group(fork_client):
    fork_client.states._get.return_value = dict(HOLD_STATE)
    result = await _call(fork_client, {"action": "retrieve", "project_id": PROJECT_ID, "state_id": "hold-state-id"})
    assert result.is_error is False
    state = _payload(result)
    assert state["group"] == "hold"
    fork_client.states._get.assert_called_once_with(f"acme/projects/{PROJECT_ID}/states/hold-state-id")


async def test_the_workspace_catalogue_falls_back_to_its_own_endpoints(fork_client):
    result = await _call(fork_client, {"action": "list"})
    assert result.is_error is False
    fork_client.workspace_states._get.assert_called_once()
    endpoint = fork_client.workspace_states._get.call_args.args[0]
    assert endpoint == "acme/states/"


async def test_a_clean_page_never_double_reads(fork_client):
    """The fallback costs nothing when the SDK parses fine: no second request."""
    fork_client.states.list.side_effect = None
    fork_client.states.list.return_value = PaginatedStateResponse.model_validate(PAGE | {"results": [BACKLOG_STATE]})
    result = await _call(fork_client, {"action": "list", "project_id": PROJECT_ID})
    assert result.is_error is False
    fork_client.states._get.assert_not_called()


async def test_an_unknown_group_keeps_its_value_and_its_extras(fork_client):
    fork_client.states._get.return_value = dict(PAGE | {"results": [HOLD_STATE | {"fork_field": "kept"}]})
    result = await _call(fork_client, {"action": "list", "project_id": PROJECT_ID})
    page = _payload(result)
    assert page["results"][0]["fork_field"] == "kept"


# --- the tolerant model, directly ---------------------------------------------


def test_tolerant_state_passes_unknown_groups_and_keeps_known_ones():
    assert TolerantState.model_validate(HOLD_STATE).group == "hold"
    assert TolerantState.model_validate(BACKLOG_STATE).group == "backlog"


def test_tolerant_page_envelopes_like_the_sdk_one():
    page = TolerantStatePage.model_validate(PAGE)
    assert isinstance(page.results[0], TolerantState)
    assert page.total_count == 1


def test_tolerant_state_is_a_state():
    """Output typing and downstream isinstance checks keep working."""
    assert isinstance(TolerantState.model_validate(HOLD_STATE), State)


# --- the write contract is untouched ------------------------------------------


async def test_create_still_refuses_an_unknown_group(fork_client):
    result = await _call(
        fork_client,
        {"action": "create", "project_id": PROJECT_ID, "name": "Hold 2", "color": "#000000", "group": "hold"},
    )
    assert result.is_error is False, "the refusal is a correctable answer, not a crash"
    text = result.content[0].text
    assert "group" in text
    fork_client.states.create.assert_not_called()


async def test_update_still_refuses_an_unknown_group(fork_client):
    result = await _call(
        fork_client,
        {"action": "update", "project_id": PROJECT_ID, "state_id": "hold-state-id", "group": "hold"},
    )
    text = result.content[0].text
    assert "group" in text
    fork_client.states.update.assert_not_called()
