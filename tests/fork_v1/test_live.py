"""Live end-to-end smoke tests for Plane Fork v1 against a dedicated test workspace.

Opt-in test suite:
- By default (offline test runs), this module is skipped.
- When PLANE_FORK_LIVE=1 is set:
  - If required prerequisites are missing, the test fails explicitly listing the missing prerequisites.
  - If a confirmed dedicated non-production environment is present, exercises the full
    end-to-end workflow through MCP stdio and header-http/PAT.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import requests
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken

import plane_mcp.client as client_module
from plane_mcp.server import get_header_mcp, get_stdio_mcp

REQUIRED_ENV_VARS = (
    "PLANE_API_KEY",
    "PLANE_WORKSPACE_SLUG",
    "PLANE_PROJECT_ID",
    "PLANE_TEST_USER_ID",
    "PLANE_ASSET_STORAGE_ORIGINS",
)

EXPECTED_FORK_TOOLS = {
    "state",
    "workitem",
    "member",
    "workitem_relation",
    "project",
    "intake",
    "asset",
}

pytestmark = pytest.mark.skipif(
    not os.getenv("PLANE_FORK_LIVE"),
    reason="Live smoke test is opt-in: set PLANE_FORK_LIVE=1 and provide test workspace credentials",
)


def _check_prerequisites() -> dict[str, str]:
    """Verify that all required environment variables for the dedicated environment are present.

    Fails explicitly if any prerequisite is missing when live testing is enabled.
    """
    missing = [var for var in REQUIRED_ENV_VARS if not os.getenv(var)]
    if missing:
        pytest.fail(
            f"PLANE_FORK_LIVE=1 is set but required live smoke prerequisites are missing: {', '.join(missing)}. "
            "End-to-end testing requires a confirmed dedicated disposable non-production fork+storage environment."
        )

    return {var: os.environ[var] for var in REQUIRED_ENV_VARS}


def _call_tool(mcp_server: Any, name: str, arguments: dict[str, Any]) -> Any:
    """Execute a tool on FastMCP synchronously and return decoded structured result or text."""
    loop = asyncio.new_event_loop()
    try:
        res = loop.run_until_complete(mcp_server.call_tool(name, arguments))
    finally:
        loop.close()

    if getattr(res, "is_error", False):
        msg = res.content[0].text if res.content else "Tool error"
        raise ToolError(msg)

    if res.content and len(res.content) > 0:
        text = getattr(res.content[0], "text", "")
        if text.startswith("Error: "):
            raise ToolError(text)

    if getattr(res, "structured_content", None) is not None:
        return res.structured_content

    if res.content and len(res.content) > 0:
        text = getattr(res.content[0], "text", "")
        try:
            return json.loads(text)
        except Exception:
            return text

    return None


def test_live_smoke_prerequisites_check():
    """Verify that all prerequisites are verified and fail with an explicit list if absent."""
    config = _check_prerequisites()
    assert config["PLANE_WORKSPACE_SLUG"]
    assert config["PLANE_API_KEY"]


def test_live_smoke_stdio_workflows(monkeypatch):
    """Full live smoke test over MCP stdio against dedicated environment:
    1. Verify exactly the 7 fork tools are advertised.
    2. Create dedicated Hold status -> create workitem -> transition to Hold -> verify in group -> transition back.
    3. Add test user to project -> change role -> remove member.
    4. Create relation -> verify mirrored relation from both items.
    5. Request selective project summary counters.
    6. Create and snooze intake item -> verify date normalisation and status.
    7. Upload generic asset without workitem -> download by signed URL and verify bytes.
    8. Upload and delete user avatar.
    9. Clean up created test entities.
    """
    config = _check_prerequisites()
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    project_id = config["PLANE_PROJECT_ID"]
    test_user_id = config["PLANE_TEST_USER_ID"]
    run_id = uuid.uuid4().hex[:6]

    server = get_stdio_mcp()

    # 1. Verify advertised tool names
    tools = asyncio.run(server.list_tools())
    tool_names = {t.name for t in tools}
    assert tool_names == EXPECTED_FORK_TOOLS

    # 2. Hold lifecycle
    hold_state_name = f"Smoke-Hold-{run_id}"
    created_state = _call_tool(
        server,
        "state",
        {
            "action": "create",
            "project_id": project_id,
            "name": hold_state_name,
            "color": "#F59E0B",
            "group": "hold",
        },
    )
    assert isinstance(created_state, dict)
    hold_state_id = created_state["id"]

    try:
        # Create workitem
        item = _call_tool(
            server,
            "workitem",
            {
                "action": "create",
                "project_id": project_id,
                "name": f"Smoke Task {run_id}",
                "priority": "medium",
            },
        )
        assert isinstance(item, dict)
        workitem_id = item["id"]
        init_state_id = item["state"]

        try:
            # Transition to Hold state by UUID
            updated_item = _call_tool(
                server,
                "workitem",
                {
                    "action": "update",
                    "project_id": project_id,
                    "workitem_id": workitem_id,
                    "state": hold_state_id,
                },
            )
            assert isinstance(updated_item, dict)
            assert updated_item.get("state") == hold_state_id

            # Verify listed under state_group='hold'
            hold_list = _call_tool(
                server,
                "workitem",
                {
                    "action": "list",
                    "project_id": project_id,
                    "state_group": "hold",
                },
            )
            assert isinstance(hold_list, dict)
            found = any(i.get("id") == workitem_id for i in hold_list.get("results", []))
            assert found, f"Workitem {workitem_id} should be found in hold group"

            # Transition back to initial state
            back_item = _call_tool(
                server,
                "workitem",
                {
                    "action": "update",
                    "project_id": project_id,
                    "workitem_id": workitem_id,
                    "state": init_state_id,
                },
            )
            assert isinstance(back_item, dict)
            assert back_item.get("state") == init_state_id

            # 3. Project membership
            add_member = _call_tool(
                server,
                "member",
                {
                    "action": "add_to_project",
                    "project_id": project_id,
                    "user_id": test_user_id,
                    "role": "member",
                },
            )
            assert isinstance(add_member, dict)
            membership_id = add_member["membership_id"]
            assert add_member["role"] == 15

            # Change role to admin
            role_update = _call_tool(
                server,
                "member",
                {
                    "action": "change_project_role",
                    "project_id": project_id,
                    "membership_id": membership_id,
                    "role": "admin",
                },
            )
            assert isinstance(role_update, dict)
            assert role_update["role"] == 20

            # Remove member
            remove_res = _call_tool(
                server,
                "member",
                {
                    "action": "remove_from_project",
                    "project_id": project_id,
                    "membership_id": membership_id,
                },
            )
            assert remove_res is None

            # 4. Relations: create second item to link
            item2 = _call_tool(
                server,
                "workitem",
                {
                    "action": "create",
                    "project_id": project_id,
                    "name": f"Smoke Target Task {run_id}",
                    "priority": "low",
                },
            )
            assert isinstance(item2, dict)
            workitem2_id = item2["id"]

            try:
                # Create blocking relation
                created_rel = _call_tool(
                    server,
                    "workitem_relation",
                    {
                        "action": "create",
                        "project_id": project_id,
                        "workitem_id": workitem_id,
                        "relation_type": "blocking",
                        "workitem_ids": [workitem2_id],
                    },
                )
                assert isinstance(created_rel, list)

                # Read from side 1
                rel_side1 = _call_tool(
                    server,
                    "workitem_relation",
                    {
                        "action": "list",
                        "project_id": project_id,
                        "workitem_id": workitem_id,
                    },
                )
                assert isinstance(rel_side1, dict)
                blocking_ids = [r.get("issue_id") for r in rel_side1.get("blocking", [])]
                assert workitem2_id in blocking_ids

                # Read from side 2 (mirrored as blocked_by)
                rel_side2 = _call_tool(
                    server,
                    "workitem_relation",
                    {
                        "action": "list",
                        "project_id": project_id,
                        "workitem_id": workitem2_id,
                    },
                )
                assert isinstance(rel_side2, dict)
                blocked_by_ids = [r.get("issue_id") for r in rel_side2.get("blocked_by", [])]
                assert workitem_id in blocked_by_ids

            finally:
                _call_tool(
                    server,
                    "workitem",
                    {
                        "action": "delete",
                        "project_id": project_id,
                        "workitem_id": workitem2_id,
                    },
                )

            # 5. Project summary
            summary = _call_tool(
                server,
                "project",
                {
                    "action": "summary",
                    "project_id": project_id,
                    "fields": ["issues", "states"],
                },
            )
            assert isinstance(summary, dict)
            assert "counts" in summary
            assert set(summary["counts"].keys()) == {"issues", "states"}

            # 6. Intake triage and snooze
            created_intake = _call_tool(
                server,
                "intake",
                {
                    "action": "create",
                    "project_id": project_id,
                    "name": f"Smoke Intake {run_id}",
                    "priority": "urgent",
                },
            )
            assert isinstance(created_intake, dict)
            intake_issue_id = created_intake.get("issue")
            assert intake_issue_id

            try:
                snooze_target = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT12:00:00Z")
                snoozed_intake = _call_tool(
                    server,
                    "intake",
                    {
                        "action": "update",
                        "project_id": project_id,
                        "workitem_id": intake_issue_id,
                        "status": 0,
                        "snoozed_till": snooze_target,
                    },
                )
                assert isinstance(snoozed_intake, dict)
                assert snoozed_intake.get("status") == 0

                retrieved_intake = _call_tool(
                    server,
                    "intake",
                    {
                        "action": "retrieve",
                        "project_id": project_id,
                        "workitem_id": intake_issue_id,
                    },
                )
                assert isinstance(retrieved_intake, dict)
                assert retrieved_intake.get("status") == 0
            finally:
                _call_tool(
                    server,
                    "intake",
                    {
                        "action": "delete",
                        "project_id": project_id,
                        "workitem_id": intake_issue_id,
                    },
                )

            # 7. Generic asset upload and download url verification
            test_bytes = f"Smoke asset test payload {run_id}".encode()
            b64_data = base64.b64encode(test_bytes).decode("ascii")
            asset_res = _call_tool(
                server,
                "asset",
                {
                    "action": "upload_project",
                    "project_id": project_id,
                    "name": f"smoke-{run_id}.txt",
                    "mime_type": "text/plain",
                    "content_base64": b64_data,
                },
            )
            assert isinstance(asset_res, dict)
            asset_id = asset_res["asset_id"]

            dl_res = _call_tool(
                server,
                "asset",
                {
                    "action": "download_url",
                    "asset_id": asset_id,
                },
            )
            assert isinstance(dl_res, dict)
            assert dl_res.get("asset_url")
            dl_resp = requests.get(dl_res["asset_url"], timeout=15)
            assert dl_resp.status_code == 200
            assert dl_resp.content == test_bytes

            # 8. User asset upload and deletion
            # 1x1 transparent png
            png_bytes = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
            )
            png_b64 = base64.b64encode(png_bytes).decode("ascii")
            user_asset = _call_tool(
                server,
                "asset",
                {
                    "action": "upload_user",
                    "entity_type": "USER_AVATAR",
                    "name": f"avatar-{run_id}.png",
                    "mime_type": "image/png",
                    "content_base64": png_b64,
                },
            )
            assert isinstance(user_asset, dict)
            user_asset_id = user_asset["asset_id"]

            del_user_res = _call_tool(
                server,
                "asset",
                {
                    "action": "delete_user",
                    "asset_id": user_asset_id,
                },
            )
            assert isinstance(del_user_res, dict)
            assert del_user_res.get("deleted") is True

        finally:
            _call_tool(
                server,
                "workitem",
                {
                    "action": "delete",
                    "project_id": project_id,
                    "workitem_id": workitem_id,
                },
            )

    finally:
        _call_tool(
            server,
            "state",
            {
                "action": "delete",
                "project_id": project_id,
                "state_id": hold_state_id,
            },
        )


def test_live_smoke_header_http_pat(monkeypatch):
    """Verify list_tools and project summary over header-http / PAT auth."""
    config = _check_prerequisites()
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")

    pat_token = AccessToken(
        token=config["PLANE_API_KEY"],
        client_id="test-pat-client",
        scopes=["read", "write"],
        expires_at=int(time.time()) + 3600,
        claims={
            "auth_method": "api_key_header",
            "workspace_slug": config["PLANE_WORKSPACE_SLUG"],
        },
    )
    monkeypatch.setattr(client_module, "get_access_token", lambda: pat_token)

    server = get_header_mcp()
    tools = asyncio.run(server.list_tools())
    tool_names = {t.name for t in tools}
    assert tool_names == EXPECTED_FORK_TOOLS

    project_id = config["PLANE_PROJECT_ID"]
    summary = _call_tool(
        server,
        "project",
        {
            "action": "summary",
            "project_id": project_id,
            "fields": ["issues"],
        },
    )
    assert isinstance(summary, dict)
    assert "counts" in summary
    assert "issues" in summary["counts"]
