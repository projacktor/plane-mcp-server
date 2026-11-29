"""Project work items on the Plane fork v1 public API.

Serves `workspaces/{slug}/projects/{project_id}/work-items/` and its UUID detail
routes with ordinary JSON. No PQL: `state_group` selection is done by scanning
pages and filtering against the group's state ids.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.state import SETTABLE_GROUPS, project_states_in_group
from plane_mcp.fork_v1.transport import ForkAPI, get_fork_api
from plane_mcp.toolkit import (
    Action,
    build_annotations,
    build_description,
    needs,
    one_of,
)

NAME = "workitem"
TITLE = "Work items"

PRIORITIES = ("urgent", "high", "medium", "low", "none")

ACTIONS = (
    Action("list", ("project_id",), ("state_group", "cursor", "per_page"), read=True),
    Action("retrieve", ("project_id", "workitem_id"), read=True),
    Action(
        "create",
        ("project_id", "name"),
        ("description_html", "priority", "state", "state_group", "assignees", "labels", "start_date", "target_date"),
    ),
    Action(
        "update",
        ("project_id", "workitem_id"),
        (
            "name",
            "description_html",
            "priority",
            "state",
            "state_group",
            "assignees",
            "labels",
            "start_date",
            "target_date",
        ),
        note="only the fields you pass are changed",
    ),
    Action("delete", ("project_id", "workitem_id"), destructive=True),
)

LEGACY: dict[str, str] = {}

FOOTER = (
    "Reads (list, retrieve) nest the state object as {id, name, color, group}; create and update echo "
    "the record with state as its UUID. On writes state and state_group are mutually exclusive: state "
    "sets one state UUID, state_group resolves the project's single state in that group and refuses "
    "when zero or several states match, listing the candidates and creating nothing. States are never "
    "matched by name. list with state_group returns scanning pages: one upstream page filtered to the "
    "group's state ids per call, keeping the upstream cursor. A page size is not a total count of "
    "matches, and an empty results page with next_page_results true is not the end of the scan: walk "
    "next_cursor until next_page_results is false. To leave hold, name the target explicitly with "
    "state=<state_id> or state_group=<group>; there is no remembered previous state. priority is one "
    f"of: {', '.join(PRIORITIES)}. start_date and target_date are YYYY-MM-DD."
)


def _state_id(item: dict) -> Any:
    """The state UUID of a work item, nested (reads) or bare (writes)."""
    ref = item.get("state")
    return ref.get("id") if isinstance(ref, dict) else ref


def _write_state_target(api: ForkAPI, project_id: str, state: str, state_group: str) -> tuple[str | None, str | None]:
    """The single state UUID a write targets, or the error refusing the write.

    A group write resolves through `project_states_in_group`: exactly one state
    must match, and zero or several candidates are both refusals -- a write never
    picks one arbitrarily and never creates a state to satisfy itself.
    """
    if not state_group:
        return state, None
    candidates = project_states_in_group(api, project_id, state_group)
    if len(candidates) == 1:
        return str(candidates[0].get("id")), None
    listed = ", ".join(f"{c.get('id')} ({c.get('name')})" for c in candidates) or "none"
    return None, (
        f"Error: state_group '{state_group}' resolves to {len(candidates)} states in project "
        f"{project_id}: {listed}. Writing needs exactly one; pass state=<state_id> to choose it explicitly."
    )


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Project work items and their hold transitions.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def workitem(
        action: Literal["list", "retrieve", "create", "update", "delete"],
        project_id: str = "",
        workitem_id: str = "",
        name: str = "",
        description_html: str = "",
        priority: str = "",
        state: str = "",
        state_group: str = "",
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        start_date: str = "",
        target_date: str = "",
        cursor: str = "",
        per_page: int = 0,
    ) -> Any:
        if error := one_of("priority", priority, PRIORITIES):
            return error
        if error := one_of("state_group", state_group, SETTABLE_GROUPS):
            return error
        if action in ("create", "update") and state and state_group:
            return (
                "Error: state and state_group are mutually exclusive on write. "
                "Pass state=<state_id> to target one state, or state_group=<group> to resolve the "
                "project's single state in that group."
            )

        if action == "list":
            if error := needs(action, project_id=project_id):
                return error
            api = get_fork_api()
            params: dict[str, Any] = {"expand": "state"}
            if cursor:
                params["cursor"] = cursor
            if per_page:
                params["per_page"] = per_page
            page = api.request("GET", api.project(project_id) + ("work-items",), params=params)
            if not isinstance(page, dict):
                raise ValueError(f"Work-items endpoint returned {type(page).__name__}, expected a page object")
            results = page.get("results") or []
            if state_group:
                ids = {str(s.get("id")) for s in project_states_in_group(api, project_id, state_group)}
                results = [item for item in results if str(_state_id(item)) in ids]
            # The upstream page's cursor and next_page_results are kept as-is: an
            # empty filtered page is still followed by more scanning pages.
            return {**page, "results": results}

        if action == "create":
            if error := needs(action, project_id=project_id, name=name):
                return error
            api = get_fork_api()
            body = _write_body(name, description_html, priority, assignees, labels, start_date, target_date)
            target, error = _write_state_target(api, project_id, state, state_group)
            if error:
                return error
            if target:
                body["state"] = target
            return api.request("POST", api.project(project_id) + ("work-items",), body=body)

        if error := needs(action, project_id=project_id, workitem_id=workitem_id):
            return error
        api = get_fork_api()
        detail = api.project(project_id) + ("work-items", workitem_id)

        if action == "retrieve":
            return api.request("GET", detail, params={"expand": "state"})

        if action == "update":
            body = _write_body(name, description_html, priority, assignees, labels, start_date, target_date)
            target, error = _write_state_target(api, project_id, state, state_group)
            if error:
                return error
            if target:
                body["state"] = target
            return api.request("PATCH", detail, body=body)

        api.request("DELETE", detail)
        return None


def _write_body(
    name: str,
    description_html: str,
    priority: str,
    assignees: list[str] | None,
    labels: list[str] | None,
    start_date: str,
    target_date: str,
) -> dict[str, Any]:
    """Only the fields the caller supplied; an omitted field is never overwritten."""
    body: dict[str, Any] = {}
    for key, value in (
        ("name", name),
        ("description_html", description_html),
        ("priority", priority),
        ("start_date", start_date),
        ("target_date", target_date),
    ):
        if value:
            body[key] = value
    # An empty list is a real answer (clear the members), so None is the only skip.
    if assignees is not None:
        body["assignees"] = assignees
    if labels is not None:
        body["labels"] = labels
    return body
