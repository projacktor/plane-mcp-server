"""The intake (triage) queue for a project, on the fork v1 Django REST API.

Intake items wrap an ordinary work item. Every action here takes the *work item*
id -- the `issue` field of an intake record -- not the intake record's own id.

The update action sends exactly one PATCH and then verifies the returned record
against every requested field: Django answers 200 even when the caller's role
silently ignores an intake change, so an unverified 200 would be a lie.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.transport import ForkAPIError, get_fork_api
from plane_mcp.toolkit import Action, build_annotations, build_description, needs, one_of, page_params

NAME = "intake"
TITLE = "Intake queue"

PRIORITIES = ("urgent", "high", "medium", "low", "none")
STATUS_VALUES = (-2, -1, 0, 1, 2)

ACTIONS = (
    Action("list", ("project_id",), ("cursor", "per_page"), read=True),
    Action("retrieve", ("project_id", "workitem_id"), read=True),
    Action("create", ("project_id", "name"), ("description_html", "priority")),
    Action(
        "update",
        ("project_id", "workitem_id"),
        (
            "name",
            "description_html",
            "priority",
            "status",
            "snoozed_till",
            "duplicate_to",
            "source",
            "source_email",
        ),
        note="one PATCH; the returned record is verified against every requested field",
    ),
    Action("delete", ("project_id", "workitem_id"), destructive=True),
)

FOOTER = (
    "workitem_id is the `issue` field of an intake record, not the record's own id. "
    "status: -2 pending, -1 declined, 0 snoozed (needs snoozed_till), 1 accepted, "
    "2 duplicate (needs duplicate_to). "
    f"priority is one of: {', '.join(PRIORITIES)}. "
    "delete removes the intake record and, when the underlying work item was never accepted "
    "(status -2, -1, 0 or 2), the underlying work item itself. "
    "Plane answers 200 even when the caller's role may not change intake fields, so update "
    "verifies the returned record and reports applied and unconfirmed fields with the actual "
    "status instead of claiming success; snoozed_till is normalised server-side to the start "
    "of the day in the project's timezone and counts as applied when it lands on the requested day."
)

LEGACY = {
    "list_intake_work_items": "list",
    "retrieve_intake_work_item": "retrieve",
    "create_intake_work_item": "create",
    "update_intake_work_item": "update",
    "delete_intake_work_item": "delete",
}


def _as_utc(value: Any) -> datetime | None:
    """Parse an ISO timestamp to aware UTC, or None when it does not parse."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _snooze_on_requested_day(requested: str, returned: Any) -> bool:
    """Whether `returned` is the server's day-start normalisation of `requested`.

    Django stores midnight of the requested day in the project's timezone, so a
    genuine echo is anywhere in the 24 h ending at the requested instant. Only a
    completely different value -- an ignored or stale snooze -- falls outside.
    """
    asked, got = _as_utc(requested), _as_utc(returned)
    if asked is None or got is None:
        return False
    elapsed = asked - got
    return timedelta(0) <= elapsed < timedelta(days=1)


def _same_work_item(requested: Any, returned: Any) -> bool:
    """UUID equality with formatting tolerance; a missing target never matches."""
    if returned is None:
        return False
    try:
        return uuid.UUID(str(requested)) == uuid.UUID(str(returned))
    except (ValueError, AttributeError, TypeError):
        return str(requested) == str(returned)


def _field_checks(record: dict[str, Any], body: dict[str, Any]) -> list[tuple[str, Any, Any, bool]]:
    """(field, requested, returned, matches) for every field the caller asked to change."""
    checks: list[tuple[str, Any, Any, bool]] = []
    for field in ("status", "source", "source_email"):
        if field in body:
            returned = record.get(field)
            checks.append((field, body[field], returned, returned == body[field]))
    if "snoozed_till" in body:
        returned = record.get("snoozed_till")
        confirmed = _snooze_on_requested_day(body["snoozed_till"], returned)
        checks.append(("snoozed_till", body["snoozed_till"], returned, confirmed))
    if "duplicate_to" in body:
        returned = record.get("duplicate_to")
        checks.append(("duplicate_to", body["duplicate_to"], returned, _same_work_item(body["duplicate_to"], returned)))
    issue_detail = record.get("issue_detail") or {}
    for field in ("name", "description_html", "priority"):
        if field in body.get("issue", {}):
            returned = issue_detail.get(field)
            checks.append((field, body["issue"][field], returned, returned == body["issue"][field]))
    return checks


def _unconfirmed_report(record: dict[str, Any], body: dict[str, Any]) -> str | None:
    """The failure message for fields the server did not reflect, or None when all applied."""
    checks = _field_checks(record, body)
    applied = [field for field, _, _, matches in checks if matches]
    unconfirmed = [
        f"{field} (requested {requested!r}, returned {returned!r})"
        for field, requested, returned, matches in checks
        if not matches
    ]
    if not unconfirmed:
        return None
    applied_text = ", ".join(applied) if applied else "none"
    return (
        "Error: intake update is not confirmed: Plane returned 200 but the record does not reflect "
        "every requested field (a role without intake edit rights is silently ignored). "
        f"applied: {applied_text}. unconfirmed: {'; '.join(unconfirmed)}. "
        f"actual status: {record.get('status')}. Nothing was retried or rolled back."
    )


def _issue_payload(name: str, description_html: str, priority: str) -> dict[str, Any]:
    """The nested work item data, holding only the fields the caller supplied."""
    payload: dict[str, Any] = {}
    if name:
        payload["name"] = name
    if description_html:
        payload["description_html"] = description_html
    if priority:
        payload["priority"] = priority
    return payload


def register(mcp: FastMCP) -> None:
    # No return annotation, deliberately: a union return makes FastMCP wrap every
    # structured result in {"result": ...}, and a dict-only annotation crashes on
    # the Error: strings that validation returns. The catalogue strips output
    # schemas from advertising anyway, so nothing is lost on the wire.
    @mcp.tool(
        name=NAME,
        description=build_description("The intake (triage) queue for a project.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def intake(
        action: Literal["list", "retrieve", "create", "update", "delete"],
        project_id: str = "",
        workitem_id: str = "",
        name: str = "",
        description_html: str = "",
        priority: str = "",
        # -2 is a real status, so status uses an explicit unset rather than 0.
        status: int | None = None,
        snoozed_till: str = "",
        duplicate_to: str = "",
        source: str = "",
        source_email: str = "",
        cursor: str = "",
        per_page: int = 0,
    ):
        if error := needs(action, project_id=project_id):
            return error
        if action in ("retrieve", "update", "delete") and (error := needs(action, workitem_id=workitem_id)):
            return error

        api = get_fork_api()
        try:
            base = api.project(project_id)
        except ValueError as exc:
            return f"Error: {exc}"

        if action == "list":
            try:
                return api.request("GET", base + ("intake-issues",), params=page_params(cursor, per_page))
            except ForkAPIError as exc:
                return f"Error: {exc}"

        if action == "retrieve":
            try:
                return api.request("GET", base + ("intake-issues", workitem_id))
            except (ForkAPIError, ValueError) as exc:
                return f"Error: {exc}"

        if action == "create":
            if error := needs(action, name=name):
                return error
            if error := one_of("priority", priority, PRIORITIES):
                return error
            try:
                payload = {"issue": _issue_payload(name, description_html, priority)}
                return api.request("POST", base + ("intake-issues",), body=payload)
            except ForkAPIError as exc:
                return f"Error: {exc}"

        if action == "update":
            if status is not None and status not in STATUS_VALUES:
                return f"Error: status must be one of: {', '.join(str(value) for value in STATUS_VALUES)}."
            if status == 0 and not snoozed_till:
                return "Error: snoozed_till is required when status=0 (snoozed)."
            if status == 2 and not duplicate_to:
                return "Error: duplicate_to is required when status=2 (duplicate)."
            if error := one_of("priority", priority, PRIORITIES):
                return error

            body: dict[str, Any] = {}
            issue_data = _issue_payload(name, description_html, priority)
            if issue_data:
                body["issue"] = issue_data
            if status is not None:
                body["status"] = status
            if snoozed_till:
                body["snoozed_till"] = snoozed_till
            if duplicate_to:
                body["duplicate_to"] = duplicate_to
            if source:
                body["source"] = source
            if source_email:
                body["source_email"] = source_email
            if not body:
                return (
                    "Error: action 'update' needs at least one field to change: "
                    "name, description_html, priority, status, snoozed_till, duplicate_to, source, source_email."
                )

            try:
                record = api.request("PATCH", base + ("intake-issues", workitem_id), body=body)
            except (ForkAPIError, ValueError) as exc:
                return f"Error: {exc}"
            if not isinstance(record, dict):
                return "Error: intake update returned no record to verify."
            if report := _unconfirmed_report(record, body):
                return report
            return record

        # action == "delete"
        try:
            api.request("DELETE", base + ("intake-issues", workitem_id))
        except (ForkAPIError, ValueError) as exc:
            return f"Error: {exc}"
        return {"deleted": True, "workitem_id": workitem_id}
