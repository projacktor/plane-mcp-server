"""Tests for fork_v1 project summary (Task 5).

Django answers a summary without `fields` with every counter, so the tool only
sends the parameter when the caller named known fields -- an unknown or empty
selection fails locally instead of silently widening to all counts.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from plane_mcp.fork_v1 import project as project_module

P = "9baf3dbc-6b35-4c58-b6ec-8f75aab7a111"
WS = "test-workspace"


@pytest.fixture
def mcp(monkeypatch):
    """A server carrying only the fork v1 project tool, registered independently."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-api-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", WS)
    server = FastMCP("fork-v1-project-test")
    project_module.register(server)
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
            res = loop.run_until_complete(mcp.call_tool(project_module.NAME, args))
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


def test_summary_requests_only_asked_fields(api, call):
    api.respond(
        "GET",
        "/summary/",
        data={"id": P, "name": "Apollo", "identifier": "APO", "counts": {"issues": 0, "states": 6}},
    )

    result = call("summary", project_id=P, fields=["issues", "states"])
    assert api.requests[0].path == f"/api/v1/workspaces/{WS}/projects/{P}/summary/"
    assert api.requests[0].params == {"fields": "issues,states"}
    assert result["counts"] == {"issues": 0, "states": 6}
    assert result["id"] == P
    assert result["name"] == "Apollo"
    assert result["identifier"] == "APO"


def test_summary_without_fields_sends_no_fields_param(api, call):
    api.respond(
        "GET",
        "/summary/",
        data={
            "id": P,
            "name": "Apollo",
            "identifier": "APO",
            "counts": {
                "members": 3,
                "states": 6,
                "labels": 1,
                "cycles": 0,
                "modules": 2,
                "issues": 9,
                "intakes": 0,
                "pages": 4,
            },
        },
    )

    result = call("summary", project_id=P)
    assert api.requests[0].params == {}
    assert result["counts"]["issues"] == 9
    assert result["counts"]["pages"] == 4


def test_summary_counts_are_djangos_not_recounted(api, call):
    api.respond(
        "GET",
        "/summary/",
        data={"id": P, "name": "Apollo", "identifier": "APO", "counts": {"issues": 41, "cycles": 3}},
    )
    result = call("summary", project_id=P, fields=["issues", "cycles"])
    assert result["counts"] == {"issues": 41, "cycles": 3}


def test_unknown_field_rejected_without_http(api, call):
    with pytest.raises(ToolError, match="fields"):
        call("summary", project_id=P, fields=["issues", "burndown"])
    assert api.get_count == 0


def test_empty_fields_list_rejected_without_http(api, call):
    """An empty selection would widen to every counter upstream; refuse it locally."""
    with pytest.raises(ToolError, match="fields"):
        call("summary", project_id=P, fields=[])
    assert api.get_count == 0


def test_forbidden_summary_is_not_zero_counts(api, call):
    api.respond(
        "GET",
        "/summary/",
        data={"detail": "You do not have permission to perform this action."},
        status_code=403,
    )
    with pytest.raises(ToolError, match="permission"):
        call("summary", project_id=P, fields=["issues"])


def test_missing_project_is_not_zero_counts(api, call):
    api.respond("GET", "/summary/", data={"error": "Project not found"}, status_code=404)
    with pytest.raises(ToolError, match="Project not found"):
        call("summary", project_id=P)
