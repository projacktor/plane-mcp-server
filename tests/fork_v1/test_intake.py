"""Contract tests for the fork v1 intake resource (Task 6).

The intake queue wraps ordinary work items: every action addresses the work item
UUID (the `issue` field of an intake record), never the intake record's own id.
The update action sends exactly one PATCH and then verifies the returned record
against every requested field, because Django answers 200 even when the caller's
role may not change intake fields.
"""

from __future__ import annotations

import asyncio

import pytest
from fastmcp.exceptions import ToolError

PROJECT_ID = "11111111-2222-4333-8444-555555555555"
ISSUE_ID = "aaaabbbb-cccc-4ddd-8eee-ffffffffffff"
OTHER_ISSUE_ID = "00001111-2222-4333-8444-555566667777"
WORKSPACE = "test-workspace"
INTAKE_PATH = f"/api/v1/workspaces/{WORKSPACE}/projects/{PROJECT_ID}/intake-issues/"
SNOOZE_DATE = "2026-12-01T09:30:00Z"


def intake_record(
    *,
    status: int = -2,
    snoozed_till: str | None = None,
    duplicate_to: str | None = None,
    source: str = "IN_APP",
    source_email: str | None = None,
    **issue_over,
):
    """A Django-shaped IntakeIssueSerializer payload; issue fields override issue_detail."""
    issue_detail = {
        "id": ISSUE_ID,
        "name": "Report a bug",
        "description_html": "<p></p>",
        "priority": "none",
        "state": {"id": "state-1", "name": "Triage", "color": "#4E5355", "group": "triage"},
    }
    issue_detail.update(issue_over)
    return {
        "id": "intake-record-1",
        "workspace": "workspace-1",
        "project": PROJECT_ID,
        "issue": ISSUE_ID,
        "status": status,
        "snoozed_till": snoozed_till,
        "duplicate_to": duplicate_to,
        "source": source,
        "source_email": source_email,
        "external_source": None,
        "external_id": None,
        "extra": {},
        "inbox": "intake-1",
        "issue_detail": issue_detail,
    }


def test_retrieve_addresses_the_issue_uuid(api, call):
    """Detail runs against /intake-issues/<issue uuid>/, the work item id, not the record id."""
    record = intake_record()
    api.respond("GET", f"/intake-issues/{ISSUE_ID}/", data=record)

    result = call("intake", "retrieve", project_id=PROJECT_ID, workitem_id=ISSUE_ID)

    assert result == record
    assert api.requests[0].path.endswith("/intake-issues/" + ISSUE_ID + "/")


def test_update_sends_one_patch_with_nested_issue_and_intake_fields(api, call):
    """A mixed update is one PATCH: issue data under `issue`, intake fields on top.

    The server normalises snoozed_till to the start of the day in the project's
    timezone, so the returned 00:00 must count as applied for a 09:30 request.
    """
    record = intake_record(status=0, snoozed_till="2026-12-01T00:00:00Z", name="Revised")
    api.respond("PATCH", "/intake-issues/", data=record)

    result = call(
        "intake",
        "update",
        project_id=PROJECT_ID,
        workitem_id=ISSUE_ID,
        name="Revised",
        status=0,
        snoozed_till=SNOOZE_DATE,
    )

    assert api.patch_count == 1
    request = api.requests[0]
    assert request.method == "PATCH"
    assert request.path.endswith("/intake-issues/" + ISSUE_ID + "/")
    assert request.body == {"issue": {"name": "Revised"}, "status": 0, "snoozed_till": SNOOZE_DATE}
    assert result == record


UPDATE_CASES = [
    (-2, {}, {}),
    (-1, {}, {}),
    (0, {"snoozed_till": "2026-12-03T18:00:00Z"}, {"snoozed_till": "2026-12-03T00:00:00Z"}),
    (1, {}, {}),
    (2, {"duplicate_to": OTHER_ISSUE_ID}, {"duplicate_to": OTHER_ISSUE_ID}),
]


@pytest.mark.parametrize(("status", "request_extra", "record_extra"), UPDATE_CASES)
def test_update_status_values(api, call, status, request_extra, record_extra):
    """Every triage decision value -2/-1/0/1/2 round-trips through a single PATCH."""
    record = intake_record(status=status, **record_extra)
    api.respond("PATCH", "/intake-issues/", data=record)

    result = call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, status=status, **request_extra)

    assert api.requests[0].body == {"status": status, **request_extra}
    assert result["status"] == status


def test_snoozed_status_requires_a_date(api, call):
    """status=0 without snoozed_till is refused before any request is sent."""
    with pytest.raises(ToolError) as exc:
        call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, status=0)

    assert "snoozed_till" in str(exc.value)
    assert api.patch_count == 0


def test_duplicate_status_requires_a_target(api, call):
    """status=2 without duplicate_to is refused before any request is sent."""
    with pytest.raises(ToolError) as exc:
        call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, status=2)

    assert "duplicate_to" in str(exc.value)
    assert api.patch_count == 0


def test_invalid_status_is_refused(api, call):
    """Only -2/-1/0/1/2 are real triage decisions."""
    with pytest.raises(ToolError) as exc:
        call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, status=5)

    assert "status must be one of" in str(exc.value)
    assert api.patch_count == 0


def test_duplicate_to_foreign_project_surfaces_the_rejection(api, call):
    """A duplicate target from another project is rejected by Django; the 400 is surfaced."""
    api.respond(
        "PATCH",
        "/intake-issues/",
        data={"duplicate_to": ["Work item must belong to the same project"]},
        status_code=400,
    )

    with pytest.raises(ToolError) as exc:
        call(
            "intake",
            "update",
            project_id=PROJECT_ID,
            workitem_id=ISSUE_ID,
            status=2,
            duplicate_to=OTHER_ISSUE_ID,
        )

    assert "same project" in str(exc.value)


def test_disabled_intake_surfaces_the_rejection(api, call):
    """A project without intake enabled is reported, not swallowed."""
    api.respond(
        "POST",
        "/intake-issues/",
        data={"error": "Intake is not enabled for this project enable it through the project's api"},
        status_code=400,
    )

    with pytest.raises(ToolError) as exc:
        call("intake", "create", project_id=PROJECT_ID, name="Fresh")

    assert "not enabled" in str(exc.value)


def test_200_with_unchanged_status_is_not_reported_as_success(api, call):
    """Django can answer 200 without applying the decision; that must not read as success."""
    api.respond("PATCH", "/intake-issues/", data=intake_record(status=-2))

    with pytest.raises(ToolError) as exc:
        call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, status=1)

    message = str(exc.value)
    assert "applied: none" in message
    assert "unconfirmed: status (requested 1, returned -2)" in message
    assert "actual status: -2" in message


def test_partially_applied_mixed_patch_reports_both_halves(api, call):
    """A mixed PATCH can land half-applied: name changed, decision ignored."""
    api.respond("PATCH", "/intake-issues/", data=intake_record(status=-2, name="Revised"))

    with pytest.raises(ToolError) as exc:
        call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, name="Revised", status=1)

    message = str(exc.value)
    assert "applied: name" in message
    assert "unconfirmed: status (requested 1, returned -2)" in message
    assert "actual status: -2" in message


def test_stale_snooze_is_not_confirmed(api, call):
    """A snooze the server did not store is reported, not normalised away."""
    api.respond("PATCH", "/intake-issues/", data=intake_record(status=0, snoozed_till="2026-12-01T00:00:00Z"))

    with pytest.raises(ToolError) as exc:
        call(
            "intake",
            "update",
            project_id=PROJECT_ID,
            workitem_id=ISSUE_ID,
            status=0,
            snoozed_till="2026-12-05T00:00:00Z",
        )

    message = str(exc.value)
    assert "applied: status" in message
    assert "unconfirmed: snoozed_till" in message


def test_hold_state_in_issue_detail_is_not_an_error(api, call):
    """A nested state in the hold group is plain data here: no ValidationError side effects."""
    record = intake_record(
        status=1,
        name="Revised",
        state={"id": "state-2", "name": "Hold", "color": "#EF4444", "group": "hold"},
    )
    api.respond("PATCH", "/intake-issues/", data=record)

    result = call("intake", "update", project_id=PROJECT_ID, workitem_id=ISSUE_ID, name="Revised", status=1)

    assert result["issue_detail"]["state"]["group"] == "hold"
    assert result["status"] == 1


def test_create_nests_issue_data_under_the_issue_key(api, call):
    """Creation sends the work item under `issue`; nothing else is invented."""
    record = intake_record(name="Fresh", priority="high")
    api.respond("POST", "/intake-issues/", data=record, status_code=201)

    result = call("intake", "create", project_id=PROJECT_ID, name="Fresh", priority="high")

    assert api.requests[0].body == {"issue": {"name": "Fresh", "priority": "high"}}
    assert result["issue_detail"]["name"] == "Fresh"


def test_list_passes_cursor_and_keeps_the_envelope(api, call):
    """Listing pages with cursor/per_page and keeps Django's envelope for the caller."""
    page = {
        "grouped_by": None,
        "sub_grouped_by": None,
        "total_count": 1,
        "next_cursor": "20:1:0",
        "prev_cursor": "20:-1:0",
        "next_page_results": True,
        "prev_page_results": False,
        "count": 1,
        "total_pages": 2,
        "total_results": 25,
        "extra_stats": None,
        "results": [intake_record()],
    }
    api.respond("GET", "/intake-issues/", data=page)

    result = call("intake", "list", project_id=PROJECT_ID, cursor="20:1:0", per_page=20)

    assert api.requests[0].params == {"cursor": "20:1:0", "per_page": "20"}
    assert result["results"] == [intake_record()]
    assert result["next_cursor"] == "20:1:0"


def test_delete_addresses_the_issue_uuid(api, call):
    """Delete runs against the issue UUID and reports what happened."""
    api.respond("DELETE", f"/intake-issues/{ISSUE_ID}/", data=None, status_code=204)

    result = call("intake", "delete", project_id=PROJECT_ID, workitem_id=ISSUE_ID)

    assert api.requests[0].method == "DELETE"
    assert api.requests[0].path.endswith("/intake-issues/" + ISSUE_ID + "/")
    assert result == {"deleted": True, "workitem_id": ISSUE_ID}


def test_delete_description_warns_about_the_underlying_work_item(fork_mcp):
    """The description must warn that delete takes the unaccepted work item with it."""
    tools = asyncio.run(fork_mcp.list_tools())
    intake_tool = next(tool for tool in tools if tool.name == "intake")

    assert "underlying" in intake_tool.description
