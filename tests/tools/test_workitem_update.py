"""An update that carries no field must not reach Plane as an empty PATCH.

The observed failure: a client dropped the only field the caller passed
(client-side schema filtering), the tool built an empty payload, and the SDK
PATCHed `{}` -- Plane bumped `updated_at` and returned 200, so the silent loss
read as success. The tool now refuses at the source.

The refusal must also travel as an MCP error (isError: true), not a successful
text reply: with isError=false on the wire the client treated the turn as
completed and never retried with a real field. It raises ToolError with the
same guidance, and the empty PATCH is prohibited while intentional null clears
and valid updates still reach Plane.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from plane_mcp.tools.workitem import WRITE_FIELDS, register

PROJECT_ID = "00000000-0000-0000-0000-000000000001"
WORK_ITEM_ID = "00000000-0000-0000-0000-000000000002"

pytestmark = pytest.mark.anyio


@pytest.fixture
def plane_client():
    return MagicMock()


async def _update(plane_client: MagicMock, arguments: dict, *, protocol: bool = False):
    """Run workitem update through a real FastMCP client.

    protocol=True returns the raw MCP result (isError visible); the default is
    the standard call_tool, which raises ToolError when isError is true.
    """
    server = FastMCP("test")
    register(server)
    with patch("plane_mcp.tools.workitem.get_plane_client_context", return_value=(plane_client, "acme")):
        async with Client(server) as client:
            if protocol:
                return await client.call_tool_mcp("workitem", {"action": "update", **arguments})
            return await client.call_tool("workitem", {"action": "update", **arguments})


async def test_an_update_with_no_fields_is_refused_as_an_mcp_error(plane_client):
    result = await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID}, protocol=True)
    assert result.isError is True, "the refusal must not read as a successful turn"
    text = result.content[0].text
    assert "no field to change" in text
    assert "state" in text, "the refusal names where to put the change"
    plane_client.work_items.update.assert_not_called()


async def test_the_refusal_raises_tool_error_for_standard_clients(plane_client):
    """call_tool surfaces the refusal as ToolError, not as a text answer."""
    with pytest.raises(ToolError) as exc_info:
        await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID})
    assert "no field to change" in str(exc_info.value)
    plane_client.work_items.update.assert_not_called()


async def test_an_update_with_a_real_field_still_reaches_plane(plane_client):
    result = await _update(
        plane_client,
        {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID, "state": "state-uuid"},
        protocol=True,
    )
    assert result.isError is False
    assert plane_client.work_items.update.call_count == 1


async def test_a_cleared_date_counts_as_a_change(plane_client):
    """null on a clearable field is an instruction, not an empty payload."""
    await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID, "start_date": None})
    assert plane_client.work_items.update.call_count == 1


async def test_the_refusal_names_every_writable_field(plane_client):
    """A caller holding the refusal must be able to retry without re-reading docs."""
    with pytest.raises(ToolError) as exc_info:
        await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID})
    message = str(exc_info.value)
    for field in WRITE_FIELDS:
        assert field in message
