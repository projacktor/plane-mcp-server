"""Work item relations over the fork v1 public API.

The fork ships eight built-in relation types and stores a direction per row,
mirroring it when read; the tool relays Django's grouping untouched and leaves
every direction decision to the backend.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.transport import get_fork_api
from plane_mcp.toolkit import Action, build_annotations, build_description, coerce_list, missing, needs, one_of

NAME = "workitem_relation"
TITLE = "Work item relations"

RELATION_TYPES = (
    "blocking",
    "blocked_by",
    "duplicate",
    "relates_to",
    "start_before",
    "start_after",
    "finish_before",
    "finish_after",
)

ACTIONS = (
    Action(
        "list",
        ("project_id", "workitem_id"),
        read=True,
        note="returns every relation grouped by its type, exactly as the fork reports it",
    ),
    Action(
        "create",
        ("project_id", "workitem_id", "relation_type", "workitem_ids"),
        note="workitem_ids may come from any project of the same workspace; the response "
        "lists what the backend actually recorded",
    ),
)

FOOTER = (
    f"relation_type is one of: {', '.join(RELATION_TYPES)}. Django stores and "
    "mirrors the direction itself -- ask from the other work item's side rather "
    "than flipping types client-side. Relations cannot be deleted through the "
    "fork's public API."
)

LEGACY: dict[str, str] = {}


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Work item relations on the fork v1 API.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def workitem_relation(
        action: Literal["list", "create"],
        project_id: str = "",
        workitem_id: str = "",
        relation_type: str = "",
        workitem_ids: list[str] | None = None,
    ) -> Any:
        api = get_fork_api()

        if error := needs(action, project_id=project_id, workitem_id=workitem_id):
            return error

        segments = (*api.project(project_id), "work-items", workitem_id, "relations")

        if action == "list":
            return api.request("GET", segments)

        targets = coerce_list(workitem_ids)
        if not targets:
            return missing(action, "workitem_ids")
        if error := one_of("relation_type", relation_type, RELATION_TYPES):
            return error
        return api.request("POST", segments, body={"relation_type": relation_type, "issues": targets})
