"""Offline wire regression: packaged MCP server against a controlled mock Plane.

Everything here crosses real process and network boundaries: the built wheel is
installed into a clean venv outside the source tree, its `plane-mcp-server`
entry point runs as a child process, and the tests speak the MCP protocol over
stdio and streamable HTTP to a mock fork REST API served on a loopback socket.

This is the locally runnable regression for the wire contract (all seven tools,
six workflows, result decoding, pagination across empty pages, snooze
verification and byte-exact file round-trips). It is deliberately *not* a
substitute for the real live acceptance against a disposable Django stand,
which stays a separate, explicitly enabled step.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests

from tests.fork_v1.mock_plane import MIRROR_TYPES, MockPlane, parse_multipart
from tests.fork_v1.wire_harness import (
    REPO_ROOT,
    PackagedServer,
    StdioWire,
    ToolCallError,
    assert_no_secret_in_logs,
    decode_call_result,
    free_port,
    http_call,
    http_tool_names,
    make_http_child,
)

EXPECTED_TOOLS = {"state", "workitem", "member", "workitem_relation", "project", "intake", "asset"}

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

INITIALIZE_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "wire-probe", "version": "0"},
    },
}


def _walk_hold_pages(wire: StdioWire, project_id: str) -> tuple[list[str], int, int]:
    """Walk workitem.list(state_group='hold', per_page=1) to the end.

    Returns (matched ids in scan order, pages seen, empty pages that continued).
    """
    matched: list[str] = []
    cursor = ""
    pages = 0
    empty_with_more = 0
    while True:
        pages += 1
        assert pages < 50, "pagination walk must terminate"
        page = wire.call(
            "workitem",
            action="list",
            project_id=project_id,
            state_group="hold",
            per_page=1,
            **({"cursor": cursor} if cursor else {}),
        )
        results = page["results"]
        for row in results:
            assert row["state"]["group"] == "hold", "state_group filtering must match on group, never on name"
        if not results and page["next_page_results"]:
            empty_with_more += 1
        matched.extend(row["id"] for row in results)
        if not page["next_page_results"]:
            break
        cursor = page["next_cursor"]
        assert cursor, "a continuing page must carry a cursor"
    return matched, pages, empty_with_more


# --------------------------------------------------------------------- wiring


def test_stdio_child_runs_installed_wheel_outside_source_tree(
    wire: StdioWire, packaged: PackagedServer, mock_plane: MockPlane, tmp_path
) -> None:
    """The smoke target is the packaged entry point, never a local import."""
    assert packaged.wheel is not None and packaged.wheel.exists()
    assert packaged.import_path.startswith(str(packaged.venv_dir))
    assert REPO_ROOT not in tmp_path.parents, "the child cwd must be outside the source tree"
    assert packaged.entrypoint.exists()

    assert wire.list_tool_names() == EXPECTED_TOOLS
    # The credential is real on the wire but never lands in the logs.
    assert_no_secret_in_logs(mock_plane.api_key, wire.read_stderr())


def test_stdio_advertises_seven_tools_with_actions(wire: StdioWire, mock_plane: MockPlane) -> None:
    assert wire.list_tool_names() == EXPECTED_TOOLS


# ------------------------------------------------------------ workflow 1: hold


def test_wire_hold_state_and_workitem_workflow(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    run = uuid.uuid4().hex[:6]
    decoy_state_id = mock_plane.states[3]["id"]  # the state named "Hold" in group started

    created = wire.call(
        "state",
        action="create",
        project_id=p,
        name=f"Smoke-Hold-{run}",
        color="#F59E0B",
        group="hold",
    )
    assert created["group"] == "hold"
    hold_state_id = created["id"]

    item = wire.call("workitem", action="create", project_id=p, name=f"Smoke Task {run}", priority="medium")
    init_state_id = item["state"]
    assert init_state_id == mock_plane.states[0]["id"], "new work items start on the default state"

    try:
        # Transition by explicit state UUID; writes echo the bare UUID.
        updated = wire.call("workitem", action="update", project_id=p, workitem_id=item["id"], state=hold_state_id)
        assert updated["state"] == hold_state_id

        # Find by group across scan pages; the decoy named "Hold" (group started) never matches.
        matched, pages, _empty = _walk_hold_pages(wire, p)
        assert item["id"] in matched
        assert pages >= 2

        # Reads nest the state object with its group.
        got = wire.call("workitem", action="retrieve", project_id=p, workitem_id=item["id"])
        assert got["state"]["id"] == hold_state_id
        assert got["state"]["group"] == "hold"

        # Return to the original state explicitly; there is no remembered state.
        back = wire.call("workitem", action="update", project_id=p, workitem_id=item["id"], state=init_state_id)
        assert back["state"] == init_state_id

        # A group write resolves to the group's single state -- the hold GROUP,
        # never the state named "Hold" that lives in another group.
        by_group = wire.call("workitem", action="update", project_id=p, workitem_id=item["id"], state_group="hold")
        assert by_group["state"] == hold_state_id
        assert by_group["state"] != decoy_state_id

        # Two hold states make a group write ambiguous: refuse, patch nothing.
        second = wire.call(
            "state", action="create", project_id=p, name=f"Smoke-Hold-2-{run}", color="#EF4444", group="hold"
        )
        patches_before = sum(1 for r in mock_plane.api_requests if r.method == "PATCH")
        with pytest.raises(ToolCallError) as refused:
            wire.call("workitem", action="update", project_id=p, workitem_id=item["id"], state_group="hold")
        assert hold_state_id in str(refused.value) and second["id"] in str(refused.value)
        patches_after = sum(1 for r in mock_plane.api_requests if r.method == "PATCH")
        assert patches_after == patches_before, "an ambiguous group write must not reach Django"
        assert wire.call("state", action="delete", project_id=p, state_id=second["id"]) is None

        # A state with work items cannot be deleted.
        with pytest.raises(ToolCallError) as busy:
            wire.call("state", action="delete", project_id=p, state_id=hold_state_id)
        assert "cannot be deleted" in str(busy.value)
    finally:
        assert wire.call("workitem", action="delete", project_id=p, workitem_id=item["id"]) is None

    assert wire.call("state", action="delete", project_id=p, state_id=hold_state_id) is None


# ---------------------------------------------------------- workflow 2: member


def test_wire_member_workflow(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    existing_user = str(uuid.uuid4())
    mock_plane.members.append({"id": str(uuid.uuid4()), "member": existing_user, "role": 15, "is_active": True})

    listed = wire.call("member", action="list_project", project_id=p)
    rows = listed["results"]
    assert rows[0]["user_id"] == existing_user, "the list reports the user UUID, never the membership id"
    assert set(rows[0]) == {"user_id", "role", "is_active"}

    test_user = str(uuid.uuid4())
    added = wire.call("member", action="add_to_project", project_id=p, user_id=test_user, role="member")
    assert added == {"membership_id": mock_plane.members[-1]["id"], "user_id": test_user, "role": 15}

    post = mock_plane.api_requests[-1]
    assert post.method == "POST" and post.path.endswith("/members/")
    assert post.json == {"member": test_user, "role": 15}

    changed = wire.call(
        "member",
        action="change_project_role",
        project_id=p,
        membership_id=added["membership_id"],
        role="admin",
    )
    assert changed["role"] == 20
    patch = mock_plane.api_requests[-1]
    assert patch.path.endswith(f"/members/{added['membership_id']}/")
    assert patch.json == {"role": 20}

    # Detail returns the person's profile; the endpoint does not report the role.
    profile = wire.call("member", action="retrieve_project", project_id=p, membership_id=added["membership_id"])
    assert profile["id"] == test_user
    assert "role" not in profile

    # Removing needs the membership id; a bare user id is refused without DELETE.
    deletes_before = sum(1 for r in mock_plane.api_requests if r.method == "DELETE")
    with pytest.raises(ToolCallError) as refused:
        wire.call("member", action="remove_from_project", project_id=p, user_id=test_user)
    assert "membership_id" in str(refused.value)
    assert sum(1 for r in mock_plane.api_requests if r.method == "DELETE") == deletes_before

    assert wire.call("member", action="remove_from_project", project_id=p, membership_id=added["membership_id"]) is None


# -------------------------------------------------------- workflow 3: relations


def test_wire_relation_workflow_mirrored(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    run = uuid.uuid4().hex[:6]
    item_a = wire.call("workitem", action="create", project_id=p, name=f"Rel A {run}", priority="high")
    item_b = wire.call("workitem", action="create", project_id=p, name=f"Rel B {run}", priority="low")
    try:
        created = wire.call(
            "workitem_relation",
            action="create",
            project_id=p,
            workitem_id=item_a["id"],
            relation_type="blocking",
            workitem_ids=[item_b["id"]],
        )
        assert isinstance(created, list), "relation create decodes as a list"
        assert [row["issue"] for row in created] == [item_b["id"]]

        post = mock_plane.api_requests[-1]
        assert post.path.endswith(f"/work-items/{item_a['id']}/relations/")
        assert post.json == {"relation_type": "blocking", "issues": [item_b["id"]]}

        side_a = wire.call("workitem_relation", action="list", project_id=p, workitem_id=item_a["id"])
        assert set(side_a) == set(MIRROR_TYPES)
        assert [(row["project_id"], row["issue_id"]) for row in side_a["blocking"]] == [(p, item_b["id"])]
        assert side_a["blocked_by"] == []

        # The backend mirrors direction; the client never flips it.
        side_b = wire.call("workitem_relation", action="list", project_id=p, workitem_id=item_b["id"])
        assert [(row["project_id"], row["issue_id"]) for row in side_b["blocked_by"]] == [(p, item_a["id"])]
        assert side_b["blocking"] == []

        # Relation rows carry the nested state, including its group.
        hold = wire.call("state", action="create", project_id=p, name=f"Rel-Hold {run}", color="#F59E0B", group="hold")
        wire.call("workitem", action="update", project_id=p, workitem_id=item_b["id"], state=hold["id"])
        side_a = wire.call("workitem_relation", action="list", project_id=p, workitem_id=item_a["id"])
        assert side_a["blocking"][0]["state"]["group"] == "hold"

        posts_before = sum(1 for r in mock_plane.api_requests if r.method == "POST")
        with pytest.raises(ToolCallError):
            wire.call(
                "workitem_relation",
                action="create",
                project_id=p,
                workitem_id=item_a["id"],
                relation_type="blocking",
                workitem_ids=[],
            )
        with pytest.raises(ToolCallError):
            wire.call(
                "workitem_relation",
                action="create",
                project_id=p,
                workitem_id=item_a["id"],
                relation_type="implements",
                workitem_ids=[item_b["id"]],
            )
        assert sum(1 for r in mock_plane.api_requests if r.method == "POST") == posts_before
    finally:
        wire.call("workitem", action="delete", project_id=p, workitem_id=item_a["id"])
        wire.call("workitem", action="delete", project_id=p, workitem_id=item_b["id"])


# ----------------------------------------------------------- workflow 4: summary


def test_wire_project_summary_workflow(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id

    summary = wire.call("project", action="summary", project_id=p, fields=["issues", "states"])
    assert summary["id"] == p
    assert set(summary["counts"]) == {"issues", "states"}
    assert summary["counts"] == {"issues": len(mock_plane.work_items), "states": len(mock_plane.states)}
    assert mock_plane.api_requests[-1].query == {"fields": "issues,states"}

    wire.call("project", action="summary", project_id=p)
    assert "fields" not in mock_plane.api_requests[-1].query

    calls_before = len(mock_plane.api_requests)
    for bad in (["bogus"], []):
        with pytest.raises(ToolCallError):
            wire.call("project", action="summary", project_id=p, fields=bad)
    assert len(mock_plane.api_requests) == calls_before, "an invalid fieldset must fail without HTTP"


# --------------------------------------------- workflow 5: intake snooze verify


def test_wire_intake_snooze_workflow(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    run = uuid.uuid4().hex[:6]

    created = wire.call("intake", action="create", project_id=p, name=f"Smoke Intake {run}", priority="urgent")
    issue_id = created["issue"]
    assert issue_id
    assert created["status"] == -2

    try:
        requested_dt = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        requested = requested_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        # One PATCH with issue data nested and triage fields on top.
        snoozed = wire.call(
            "intake",
            action="update",
            project_id=p,
            workitem_id=issue_id,
            name="Revised",
            status=0,
            snoozed_till=requested,
        )
        patch = mock_plane.api_requests[-1]
        assert patch.method == "PATCH"
        assert patch.path.endswith(f"/intake-issues/{issue_id}/")
        assert patch.json == {"issue": {"name": "Revised"}, "status": 0, "snoozed_till": requested}

        # The update is verified: status applied and the snooze landed on the
        # requested day (Django floors it to the start of the day).
        assert snoozed["status"] == 0
        assert snoozed["issue_detail"]["name"] == "Revised"
        returned = datetime.strptime(snoozed["snoozed_till"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        assert returned.strftime("%Y-%m-%dT00:00:00Z") == snoozed["snoozed_till"]
        assert timedelta(0) <= requested_dt - returned < timedelta(days=1), "snooze must land on the requested day"

        retrieved = wire.call("intake", action="retrieve", project_id=p, workitem_id=issue_id)
        assert retrieved["status"] == 0
        assert retrieved["snoozed_till"] == snoozed["snoozed_till"]

        # A 200 that silently ignores the change must never be reported as success.
        mock_plane.intake_ignores_patch = True
        try:
            with pytest.raises(ToolCallError) as unconfirmed:
                wire.call("intake", action="update", project_id=p, workitem_id=issue_id, status=1)
            message = str(unconfirmed.value)
            assert "not confirmed" in message
            assert "unconfirmed: status (requested 1, returned" in message
            # The report names the applied/unconfirmed fields and the actual status.
            actual = next(row["status"] for row in mock_plane.intake if row["issue"] == issue_id)
            assert f"actual status: {actual}" in message
        finally:
            mock_plane.intake_ignores_patch = False

        deleted = wire.call("intake", action="delete", project_id=p, workitem_id=issue_id)
        assert deleted == {"deleted": True, "workitem_id": issue_id}
        issue_id = None
    finally:
        if issue_id is not None:
            wire.call("intake", action="delete", project_id=p, workitem_id=issue_id)


# ------------------------------------------------- workflow 6: assets and bytes


def test_wire_asset_bytes_workflow(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    run = uuid.uuid4().hex[:6]
    payload = b"wire-asset-\x00\x01\x02\xff-bytes-" + run.encode()
    name = f"wire-{run}.bin"
    mime = "application/octet-stream"

    start = len(mock_plane.requests)
    uploaded = wire.call(
        "asset",
        action="upload_project",
        project_id=p,
        name=name,
        mime_type=mime,
        content_base64=base64.b64encode(payload).decode("ascii"),
    )
    assert uploaded == {"asset_id": uploaded["asset_id"], "asset_name": name, "asset_type": mime, "size": len(payload)}
    assert "policy" not in json.dumps(uploaded), "signing fields never travel to the client"

    # Three phases in order: register on Plane, bytes to storage, confirm on Plane.
    phases = mock_plane.requests[start : start + 3]
    kinds = [
        "POST storage" if r.is_storage else ("PATCH Plane" if r.method == "PATCH" else "POST Plane") for r in phases
    ]
    assert kinds == ["POST Plane", "POST storage", "PATCH Plane"]

    register, storage, confirm = phases
    assert register.json == {"project_id": p, "name": name, "type": mime, "size": len(payload)}
    assert not any(key in storage.headers for key in ("x-api-key", "authorization", "cookie"))
    fields, file_part = parse_multipart(storage.body, storage.headers["content-type"])
    assert file_part["name"] == "file"
    assert file_part["filename"] == name
    assert file_part["mime"] == mime
    assert file_part["bytes"] == payload, "the exact uploaded bytes must reach storage"
    assert "x-amz-signature" in fields
    assert confirm.json == {}
    assert confirm.path.endswith(f"/assets/{uploaded['asset_id']}/")

    # The signed link returns the exact same bytes over the network.
    link = wire.call("asset", action="download_url", asset_id=uploaded["asset_id"])
    assert set(link) == {"asset_url", "asset_id", "asset_name", "asset_type"}
    download = requests.get(link["asset_url"], timeout=15)
    assert download.status_code == 200
    assert download.content == payload, "downloaded bytes must match the upload byte for byte"

    user_asset = wire.call(
        "asset",
        action="upload_user",
        entity_type="USER_AVATAR",
        name=f"avatar-{run}.png",
        mime_type="image/png",
        content_base64=base64.b64encode(PNG_1PX).decode("ascii"),
    )
    assert user_asset["entity_type"] == "USER_AVATAR"
    deleted = wire.call("asset", action="delete_user", asset_id=user_asset["asset_id"])
    assert deleted == {"deleted": True, "asset_id": user_asset["asset_id"]}

    assert_no_secret_in_logs(mock_plane.api_key, wire.read_stderr())


# ------------------------------------------------------------------- decoding


def test_wire_decoding_list_text_none(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    run = uuid.uuid4().hex[:6]
    item_a = wire.call("workitem", action="create", project_id=p, name=f"Dec A {run}", priority="low")
    item_b = wire.call("workitem", action="create", project_id=p, name=f"Dec B {run}", priority="low")
    added = wire.call("member", action="add_to_project", project_id=p, user_id=str(uuid.uuid4()), role="member")

    # list: no structured content; the text block carries the JSON array.
    raw_list = wire.call_raw(
        "workitem_relation",
        action="create",
        project_id=p,
        workitem_id=item_a["id"],
        relation_type="relates_to",
        workitem_ids=[item_b["id"]],
    )
    assert not raw_list.isError
    assert raw_list.structuredContent is None
    decoded_list = decode_call_result(raw_list)
    assert isinstance(decoded_list, list)
    assert decoded_list == json.loads(raw_list.content[0].text)

    # dict: structured content mirrors the JSON text.
    raw_dict = wire.call_raw("project", action="summary", project_id=p, fields=["issues"])
    assert raw_dict.structuredContent is not None
    assert decode_call_result(raw_dict) == raw_dict.structuredContent
    assert json.loads(raw_dict.content[0].text) == raw_dict.structuredContent

    # None: no content at all.
    raw_none = wire.call_raw("member", action="remove_from_project", project_id=p, membership_id=added["membership_id"])
    assert not raw_none.isError
    assert list(raw_none.content) == []
    assert raw_none.structuredContent is None
    assert decode_call_result(raw_none) is None

    # text: validation refusals travel as plain Error: text, decoded as errors.
    raw_text = wire.call_raw(
        "workitem",
        action="create",
        project_id=p,
        name="bad",
        state="11111111-1111-1111-1111-111111111111",
        state_group="hold",
    )
    text = raw_text.content[0].text
    assert text.startswith("Error: ")
    with pytest.raises(ToolCallError) as excinfo:
        decode_call_result(raw_text)
    assert str(excinfo.value) == text

    wire.call("workitem", action="delete", project_id=p, workitem_id=item_a["id"])
    wire.call("workitem", action="delete", project_id=p, workitem_id=item_b["id"])


# ------------------------------------------------------ pagination empty pages


def test_wire_pagination_across_empty_pages(wire: StdioWire, mock_plane: MockPlane) -> None:
    p = mock_plane.project_id
    hold = wire.call("state", action="create", project_id=p, name="Scan Hold", color="#F59E0B", group="hold")
    backlog_id = mock_plane.states[0]["id"]

    def seed(name: str, state_id: str) -> str:
        item_id = str(uuid.uuid4())
        mock_plane.work_items.append(
            {
                "id": item_id,
                "name": name,
                "description_html": "",
                "priority": "low",
                "state": state_id,
                "assignees": [],
                "labels": [],
                "start_date": None,
                "target_date": None,
            }
        )
        return item_id

    hold_one = seed("hold one", hold["id"])
    seed("plain two", backlog_id)
    hold_three = seed("hold three", hold["id"])

    matched, pages, empty_with_more = _walk_hold_pages(wire, p)

    assert matched == [hold_one, hold_three]
    assert pages == 4, "the scan walks every upstream page, including empty filtered ones"
    assert empty_with_more == 2, "an empty filtered page with more pages ahead is not the end of the scan"

    # Page sizes and totals describe scanning pages, not counts of matches.
    first = wire.call("workitem", action="list", project_id=p, state_group="hold", per_page=1)
    assert first["total_results"] == len(mock_plane.work_items)
    assert len(first["results"]) <= 1


# -------------------------------------------------------- streamable http PAT


def test_wire_http_pat_missing_wrong_success_headers(packaged: PackagedServer, mock_plane: MockPlane, tmp_path) -> None:
    port = free_port()
    child = make_http_child(packaged, mock_plane, tmp_path, port)
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

        missing = requests.post(child.mcp_url, json=INITIALIZE_PAYLOAD, headers=headers, timeout=15)
        assert missing.status_code == 401, "a request without the PAT must be rejected"

        wrong = requests.post(
            child.mcp_url,
            json=INITIALIZE_PAYLOAD,
            headers={
                **headers,
                "Authorization": "Bearer definitely-not-the-key",
                "x-workspace-slug": mock_plane.workspace_slug,
            },
            timeout=15,
        )
        assert wrong.status_code == 401, "a wrong PAT must be rejected"

        no_workspace = requests.post(
            child.mcp_url,
            json=INITIALIZE_PAYLOAD,
            headers={**headers, "Authorization": f"Bearer {mock_plane.api_key}"},
            timeout=15,
        )
        assert no_workspace.status_code == 401, "a valid PAT without the workspace header must be rejected"

        auth = {
            "Authorization": f"Bearer {mock_plane.api_key}",
            "x-workspace-slug": mock_plane.workspace_slug,
        }
        import asyncio

        names = asyncio.run(http_tool_names(child.mcp_url, auth))
        assert names == EXPECTED_TOOLS

        summary = asyncio.run(
            http_call(
                child.mcp_url,
                auth,
                "project",
                {"action": "summary", "project_id": mock_plane.project_id, "fields": ["issues"]},
            )
        )
        assert summary["id"] == mock_plane.project_id
    finally:
        logs = child.read_stderr()
        child.close()
        assert_no_secret_in_logs(mock_plane.api_key, logs)
