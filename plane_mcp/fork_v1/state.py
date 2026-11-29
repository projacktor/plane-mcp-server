"""Project workflow states on the Plane fork v1 public API.

Serves `workspaces/{slug}/projects/{project_id}/states/` and its UUID detail
routes with ordinary JSON. Triage is Plane-owned: the endpoint never lists it,
and writes cannot select it.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.transport import ForkAPI, get_fork_api
from plane_mcp.toolkit import (
    Action,
    build_annotations,
    build_description,
    needs,
    one_of,
)

NAME = "state"
TITLE = "Workflow states"

TRIAGE = "triage"
SETTABLE_GROUPS = ("backlog", "unstarted", "hold", "started", "completed", "cancelled")

ACTIONS = (
    Action("list", ("project_id",), ("cursor", "per_page"), read=True),
    Action("retrieve", ("project_id", "state_id"), read=True),
    Action(
        "create",
        ("project_id", "name", "color"),
        ("description", "sequence", "group", "default", "external_source", "external_id"),
    ),
    Action("update", ("project_id", "state_id"), ("name", "color", "description", "sequence", "group", "default")),
    Action("delete", ("project_id", "state_id"), destructive=True),
)

LEGACY: dict[str, str] = {}

FOOTER = (
    f"group is one of: {', '.join(SETTABLE_GROUPS)}. triage is Plane-owned: it cannot be created, "
    "updated or listed here. color is a hex code such as #EF4444. sequence and default are real "
    "values, not sentinels: sequence=0 and default=False are sent as given. A state with work items "
    "cannot be deleted."
)


def project_states_in_group(api: ForkAPI, project_id: str, group: str) -> list[dict]:
    """Every project state whose `group` matches, across all pages of `states/`.

    Matches the group value, never the name: a state named "Hold" in another
    group is not a candidate. Does not create a state when the group has none.
    Raises ValueError when the cursor stops advancing, so a truncated scan is
    never returned as the complete candidate list.
    """
    states: list[dict] = []
    cursor = ""
    seen: set[str] = set()
    while True:
        page = api.request(
            "GET",
            api.project(project_id) + ("states",),
            params={"cursor": cursor} if cursor else None,
        )
        if not isinstance(page, dict):
            raise ValueError(f"States endpoint returned {type(page).__name__}, expected a page object")
        for state in page.get("results") or []:
            if state.get("group") == group:
                states.append(state)
        if not page.get("next_page_results"):
            return states
        next_cursor = page.get("next_cursor") or ""
        if not next_cursor or next_cursor in seen or next_cursor == cursor:
            raise ValueError(
                f"Pagination cursor {next_cursor!r} is not advancing while scanning states for "
                f"group {group!r}; refusing to return a truncated result as complete."
            )
        seen.add(next_cursor)
        cursor = next_cursor


def _write_body(
    name: str,
    color: str,
    description: str,
    sequence: float | None,
    group: str,
    default: bool | None,
    external_source: str,
    external_id: str,
) -> dict[str, Any]:
    """Only the fields the caller supplied; sequence=0 and default=False survive."""
    body: dict[str, Any] = {}
    for key, value in (
        ("name", name),
        ("color", color),
        ("description", description),
        ("group", group),
        ("external_source", external_source),
        ("external_id", external_id),
    ):
        if value:
            body[key] = value
    if sequence is not None:
        body["sequence"] = sequence
    if default is not None:
        body["default"] = default
    return body


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Project workflow states.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def state(
        action: Literal["list", "retrieve", "create", "update", "delete"],
        project_id: str = "",
        state_id: str = "",
        name: str = "",
        color: str = "",
        description: str = "",
        # 0 is a real sequence value and False a real default, so neither uses a sentinel.
        sequence: float | None = None,
        group: str = "",
        default: bool | None = None,
        external_source: str = "",
        external_id: str = "",
        cursor: str = "",
        per_page: int = 0,
    ) -> Any:
        if error := one_of("group", group, SETTABLE_GROUPS):
            return error

        if action == "list":
            if error := needs(action, project_id=project_id):
                return error
            params = {}
            if cursor:
                params["cursor"] = cursor
            if per_page:
                params["per_page"] = per_page
            api = get_fork_api()
            return api.request("GET", api.project(project_id) + ("states",), params=params or None)

        if action == "create":
            if error := needs(action, project_id=project_id, name=name, color=color):
                return error
            api = get_fork_api()
            body = _write_body(name, color, description, sequence, group, default, external_source, external_id)
            return api.request("POST", api.project(project_id) + ("states",), body=body)

        if error := needs(action, project_id=project_id, state_id=state_id):
            return error
        api = get_fork_api()
        detail = api.project(project_id) + ("states", state_id)

        if action == "retrieve":
            return api.request("GET", detail)

        if action == "update":
            body = _write_body(name, color, description, sequence, group, default, external_source, external_id)
            return api.request("PATCH", detail, body=body)

        api.request("DELETE", detail)
        return None
