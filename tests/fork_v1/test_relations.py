"""Tests for fork_v1 work item relations (Task 4).

The fork stores a direction per relation row and mirrors it on read, so the
tool relays Django's groups untouched: no client-side flipping, no echo of
requested ids that the backend did not actually record.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from plane_mcp.fork_v1 import workitem_relation as relation_module

P = "9baf3dbc-6b35-4c58-b6ec-8f75aab7a111"  # project id
P2 = "af1c4e2d-3b46-4f59-8c6a-90e2bc550222"  # another project in the same workspace
A = "3a1b8c2d-4e5f-4a60-9d71-8e93cc660333"  # the work item in the URL
B = "4b2c9d3e-5f60-4b71-ae82-9fa4dd770444"
C = "5c3dae4f-6071-4c82-bf93-a0b5ee880555"
HOLD = "6d4ebf50-7182-4d93-c0a4-b1c6ff990666"  # related item sitting in a Hold state
WS = "test-workspace"


def _empty_groups() -> dict:
    return {kind: [] for kind in relation_module.RELATION_TYPES}


@pytest.fixture
def mcp(monkeypatch):
    """A server carrying only the fork v1 relation tool, registered independently."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-api-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", WS)
    server = FastMCP("fork-v1-relations-test")
    relation_module.register(server)
    return server


@pytest.fixture
def call(mcp):
    """Real FastMCP call_tool: decoded result, or ToolError on a tool error."""

    def _call(action=None, **kwargs):
        args = dict(kwargs)
        if action is not None:
            args["action"] = action
        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(mcp.call_tool(relation_module.NAME, args))
        finally:
            loop.close()

        if getattr(res, "is_error", False):
            raise ToolError(res.content[0].text if res.content else "Tool error")
        if res.content:
            text = getattr(res.content[0], "text", "")
            if text.startswith("Error: "):
                raise ToolError(text)
        if getattr(res, "structured_content", None) is not None:
            return res.structured_content
        if res.content:
            text = getattr(res.content[0], "text", "")
            try:
                return json.loads(text)
            except Exception:
                return text
        return None

    return _call


@pytest.mark.parametrize("kind", sorted(relation_module.RELATION_TYPES))
def test_create_posts_type_and_ids(api, call, kind):
    """Every type posts the same body shape; direction decisions belong to Django."""
    recorded = [{"id": B, "relation_type": "blocked_by", "name": "B"}]
    api.respond("POST", f"/work-items/{A}/relations/", data=recorded, status_code=201)

    result = call("create", project_id=P, workitem_id=A, relation_type=kind, workitem_ids=[B, C])
    post = api.requests[0]
    assert post.path.endswith(f"/work-items/{A}/relations/")
    assert post.body == {"relation_type": kind, "issues": [B, C]}
    assert result == recorded


def test_create_reports_only_what_django_recorded(api, call):
    """A target the backend skipped (unknown id, duplicate) must not be echoed as created."""
    api.respond("POST", f"/work-items/{A}/relations/", data=[{"id": B, "relation_type": "blocked_by"}], status_code=201)
    result = call("create", project_id=P, workitem_id=A, relation_type="blocking", workitem_ids=[B, C])
    assert isinstance(result, list) and len(result) == 1
    assert all(row.get("id") in (B,) for row in result)


def test_create_accepts_other_project_in_same_workspace(api, call):
    """Relations cross projects within the workspace; the tool must not forbid that."""
    api.respond("POST", f"/work-items/{A}/relations/", data=[{"id": HOLD}], status_code=201)
    result = call("create", project_id=P, workitem_id=A, relation_type="relates_to", workitem_ids=[HOLD])
    assert api.requests[0].body == {"relation_type": "relates_to", "issues": [HOLD]}
    assert result == [{"id": HOLD}]


def test_create_rejects_empty_id_list(api, call):
    with pytest.raises(ToolError, match="workitem_ids"):
        call("create", project_id=P, workitem_id=A, relation_type="blocking", workitem_ids=[])
    assert api.post_count == 0


def test_create_rejects_unknown_type(api, call):
    with pytest.raises(ToolError, match="relation_type"):
        call("create", project_id=P, workitem_id=A, relation_type="implements", workitem_ids=[B])
    assert api.post_count == 0


def test_list_groups(api, call):
    payload = {
        **_empty_groups(),
        "blocking": [{"project_id": P2, "issue_id": B}],
        "relates_to": [{"project_id": P, "issue_id": C}],
    }
    api.respond("GET", f"/work-items/{A}/relations/", data=payload)

    result = call("list", project_id=P, workitem_id=A)
    assert api.requests[0].path.endswith(f"/work-items/{A}/relations/")
    assert result["blocking"] == [{"project_id": P2, "issue_id": B}]
    assert result["relates_to"] == [{"project_id": P, "issue_id": C}]
    assert result["blocked_by"] == []


def test_list_mirrors_without_client_side_flip(api, call):
    """From B's side Django reports blocked_by; the tool must pass that through as-is."""
    payload = {**_empty_groups(), "blocked_by": [{"project_id": P, "issue_id": A}]}
    api.respond("GET", f"/work-items/{B}/relations/", data=payload)

    result = call("list", project_id=P, workitem_id=B)
    assert result == payload, "the tool must not flip relation direction client-side"


def test_list_passes_nested_hold_results(api, call):
    """Related items carry their state; a Hold group must survive the pass-through."""
    payload = {
        **_empty_groups(),
        "relates_to": [{"project_id": P2, "issue_id": HOLD, "state": {"id": "s1", "group": "hold"}}],
    }
    api.respond("GET", f"/work-items/{A}/relations/", data=payload)

    result = call("list", project_id=P, workitem_id=A)
    assert result["relates_to"][0]["state"]["group"] == "hold"


def test_schema_offers_list_and_create_only(mcp):
    """The fork has no public relation deletion; the schema must not offer one."""

    async def _read_schema():
        tool = await mcp.get_tool(relation_module.NAME)
        return tool.parameters["properties"]["action"]

    action_schema = asyncio.run(_read_schema())
    values = action_schema.get("enum") or [v.get("const") for v in action_schema.get("anyOf", [])]
    assert set(values) == {"list", "create"}
    assert "delete" not in values
