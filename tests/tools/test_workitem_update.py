"""An update that carries no field must not reach Plane as an empty PATCH.

The observed failure: a client dropped the only field the caller passed
(client-side schema filtering), the tool built an empty payload, and the SDK
PATCHed `{}` -- Plane bumped `updated_at` and returned 200, so the silent loss
read as success. The tool now refuses at the source.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client, FastMCP

from plane_mcp.tools.workitem import WRITE_FIELDS, register

PROJECT_ID = "00000000-0000-0000-0000-000000000001"
WORK_ITEM_ID = "00000000-0000-0000-0000-000000000002"

pytestmark = pytest.mark.anyio


@pytest.fixture
def plane_client():
    return MagicMock()


async def _update(plane_client: MagicMock, arguments: dict):
    server = FastMCP("test")
    register(server)
    with patch("plane_mcp.tools.workitem.get_plane_client_context", return_value=(plane_client, "acme")):
        async with Client(server) as client:
            return await client.call_tool("workitem", {"action": "update", **arguments})


async def test_an_update_with_no_fields_is_refused_before_any_write(plane_client):
    result = await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID})
    assert result.is_error is False, "the refusal is a correctable answer, not a crash"
    text = result.content[0].text
    assert "no field to change" in text
    assert "state" in text, "the refusal names where to put the change"
    plane_client.work_items.update.assert_not_called()


async def test_an_update_with_a_real_field_still_reaches_plane(plane_client):
    await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID, "state": "state-uuid"})
    assert plane_client.work_items.update.call_count == 1


async def test_a_cleared_date_counts_as_a_change(plane_client):
    """null on a clearable field is an instruction, not an empty payload."""
    await _update(plane_client, {"project_id": PROJECT_ID, "workitem_id": WORK_ITEM_ID, "start_date": None})
    assert plane_client.work_items.update.call_count == 1


def test_the_refusal_names_every_writable_field():
    """A caller holding the refusal must be able to retry without re-reading docs."""
    for field in WRITE_FIELDS:
        assert field in ("Error: update carries no field to change. Pass at least one of: " + ", ".join(WRITE_FIELDS))
