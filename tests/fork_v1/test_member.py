"""Tests for fork_v1 project memberships (Task 3).

The fork's public API addresses a membership by its own UUID and never exposes
it in the lite list, which reports each person's *user* id. These tests pin the
identifier discipline: list shows user ids, mutations need membership ids.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from plane_mcp.fork_v1 import member as member_module

P = "9baf3dbc-6b35-4c58-b6ec-8f75aab7a111"  # project id
U = "c1e1804a-5b53-4a68-9d11-6ef0aa220222"  # user id (a person)
U2 = "d2f2915b-6c64-4b79-ae22-7f01bb330333"  # second user id
M = "e303a26c-7d75-4c8a-bf33-8012cc440444"  # membership id
WS = "test-workspace"
BASE = f"/api/v1/workspaces/{WS}/projects/{P}"


def _page(results, *, next_cursor="100:0:0", prev_cursor="0:-1:0", next_page=True, prev_page=False):
    """A Django cursor-pagination envelope like BasePaginator.paginate returns."""
    return {
        "grouped_by": "",
        "sub_grouped_by": "",
        "total_count": len(results),
        "count": len(results),
        "next_cursor": next_cursor,
        "prev_cursor": prev_cursor,
        "next_page_results": next_page,
        "prev_page_results": prev_page,
        "total_pages": 2,
        "total_results": len(results) + 1,
        "extra_stats": None,
        "results": results,
    }


@pytest.fixture
def mcp(monkeypatch):
    """A server carrying only the fork v1 member tool, registered independently."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-api-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", WS)
    server = FastMCP("fork-v1-member-test")
    member_module.register(server)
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
            res = loop.run_until_complete(mcp.call_tool(member_module.NAME, args))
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


def test_member_ids(api, call):
    """add returns the membership id, update patches by membership id with role only."""
    api.respond("POST", "/members/", data={"id": M, "member": U, "role": 15}, status_code=201)

    add_result = call("add_to_project", project_id=P, user_id=U)
    assert add_result == {"membership_id": M, "user_id": U, "role": 15}
    post = api.requests[0]
    assert post.path == f"{BASE}/members/"
    assert post.body == {"member": U, "role": 15}, "default role must be member (15)"

    api.respond("PATCH", f"/members/{M}/", data={"id": M, "member": U, "role": 5})

    patch_result = call("change_project_role", project_id=P, membership_id=M, role="guest")
    patch = api.requests[1]
    assert patch.path.endswith(f"/members/{M}/")
    assert patch.body == {"role": 5}
    assert patch_result == {"membership_id": M, "user_id": U, "role": 5}


def test_add_with_explicit_and_numeric_role(api, call):
    """role accepts admin|member|guest and their integer values."""
    api.respond("POST", "/members/", data={"id": M, "member": U, "role": 20}, status_code=201)
    result = call("add_to_project", project_id=P, user_id=U, role="admin")
    assert api.requests[0].body == {"member": U, "role": 20}
    assert result == {"membership_id": M, "user_id": U, "role": 20}

    api.respond("POST", "/members/", data={"id": M, "member": U2, "role": 5}, status_code=201)
    call("add_to_project", project_id=P, user_id=U2, role="5")
    assert api.requests[1].body == {"member": U2, "role": 5}


def test_invalid_role_rejected_before_http(api, call):
    with pytest.raises(ToolError, match="role"):
        call("add_to_project", project_id=P, user_id=U, role="owner")
    assert api.post_count == 0


def test_existing_user_only(api, call):
    """remove needs the membership id; the public list never exposes it."""
    with pytest.raises(ToolError, match="membership"):
        call("remove_from_project", project_id=P, user_id=U)
    assert api.delete_count == 0


def test_remove_by_membership(api, call):
    api.respond("DELETE", f"/members/{M}/", status_code=204)
    assert call("remove_from_project", project_id=P, membership_id=M) is None
    assert api.requests[0].path.endswith(f"/members/{M}/")
    assert api.delete_count == 1


def test_list_maps_user_ids_and_follows_pages(api, call):
    """The lite list reports the user's UUID, role and activity -- never a membership id."""
    api.respond(
        "GET",
        "/project-members-lite/",
        data=_page(
            [
                {
                    "id": U,
                    "first_name": "Ada",
                    "display_name": "ada",
                    "role": 15,
                    "is_active": True,
                    "is_bot": False,
                },
                {"id": U2, "display_name": "bob", "role": 5, "is_active": False, "is_bot": False},
            ],
            next_cursor="100:1:0",
        ),
    )

    result = call("list_project", project_id=P)
    assert api.requests[0].path == f"{BASE}/project-members-lite/"
    assert result["results"] == [
        {"user_id": U, "role": 15, "is_active": True},
        {"user_id": U2, "role": 5, "is_active": False},
    ]
    assert result["next_cursor"] == "100:1:0"
    assert result["next_page_results"] is True

    api.respond(
        "GET",
        "/project-members-lite/",
        data=_page([{"id": U2, "display_name": "bob", "role": 5, "is_active": True}], next_page=False),
    )
    second = call("list_project", project_id=P, cursor="100:1:0", per_page=100)
    assert api.requests[1].params == {"cursor": "100:1:0", "per_page": "100"}
    assert second["results"] == [{"user_id": U2, "role": 5, "is_active": True}]


def test_list_permission_error_propagates(api, call):
    api.respond(
        "GET",
        "/project-members-lite/",
        data={"detail": "You do not have permission to perform this action."},
        status_code=403,
    )
    with pytest.raises(ToolError, match="permission"):
        call("list_project", project_id=P)


def test_detail_get_returns_user_profile_not_role(api, call):
    """The detail endpoint really returns the person's profile; do not invent a role."""
    api.respond(
        "GET",
        f"/members/{M}/",
        data={"id": U, "first_name": "Ada", "last_name": "L", "display_name": "ada", "avatar_url": None},
    )
    result = call("retrieve_project", project_id=P, membership_id=M)
    assert result == {"id": U, "first_name": "Ada", "last_name": "L", "display_name": "ada", "avatar_url": None}
    assert "role" not in result


def test_role_raise_for_workspace_guest_not_retried(api, call):
    """Django refuses a project role above the member's workspace role; one POST, no retry."""
    api.respond(
        "POST",
        "/members/",
        data={"role": ["You cannot assign a role higher than the member's workspace role"]},
        status_code=400,
    )
    with pytest.raises(ToolError, match="workspace role"):
        call("add_to_project", project_id=P, user_id=U, role="member")
    assert api.post_count == 1
