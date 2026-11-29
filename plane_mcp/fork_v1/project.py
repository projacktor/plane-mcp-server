"""Project summary over the fork v1 public API.

Django answers a summary without a `fields` parameter with *every* counter, so
an unknown or empty selection is refused locally rather than silently widened.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.transport import get_fork_api
from plane_mcp.toolkit import Action, build_annotations, build_description, needs

NAME = "project"
TITLE = "Project summary"

SUMMARY_FIELDS = (
    "members",
    "states",
    "labels",
    "cycles",
    "modules",
    "issues",
    "intakes",
    "pages",
)

ACTIONS = (
    Action(
        "summary",
        ("project_id",),
        ("fields",),
        read=True,
        note=f"counts only, as the fork reports them; fields is a subset of: {', '.join(SUMMARY_FIELDS)}",
    ),
)

FOOTER = (
    "Returns the project's id, name, identifier and requested counters. Omit "
    "fields for all of them; a named selection must list known fields only. "
    "Permission errors surface as errors, never as zero counts."
)

LEGACY: dict[str, str] = {}


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Project summary on the fork v1 API.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def project(
        action: Literal["summary"],
        project_id: str = "",
        fields: list[str] | None = None,
    ) -> Any:
        api = get_fork_api()

        if error := needs(action, project_id=project_id):
            return error

        if fields is None:
            return api.request("GET", (*api.project(project_id), "summary"))

        unknown = [field for field in fields if field not in SUMMARY_FIELDS]
        if not fields or unknown:
            asked = ", ".join(fields) if fields else "(empty)"
            return (
                "Error: fields must be a subset of: "
                f"{', '.join(SUMMARY_FIELDS)}. Got: {asked}. Omit fields for every counter."
            )
        return api.request(
            "GET",
            (*api.project(project_id), "summary"),
            params={"fields": ",".join(fields)},
        )
