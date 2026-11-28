"""Project memberships over the fork v1 public API.

The fork addresses a membership by its own UUID and exposes no route from a
user id to one, so the list reports each person's *user* id while changes need
the membership id recorded when the member was added.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from plane_mcp.fork_v1.transport import ForkAPI, get_fork_api
from plane_mcp.toolkit import Action, build_annotations, build_description, missing, needs

NAME = "member"
TITLE = "Project members"

ROLE_VALUES = {"admin": 20, "member": 15, "guest": 5}

ACTIONS = (
    Action(
        "list_project",
        ("project_id",),
        ("cursor", "per_page"),
        read=True,
        note="each row's user_id is the person's UUID, never a membership id",
    ),
    Action(
        "retrieve_project",
        ("project_id", "membership_id"),
        read=True,
        note="returns the person's profile; this endpoint does not report the project role",
    ),
    Action(
        "add_to_project",
        ("project_id", "user_id"),
        ("role",),
        note="role is admin|member|guest, default member; the response carries the new membership_id",
    ),
    Action(
        "change_project_role",
        ("project_id", "membership_id", "role"),
        note="role is admin|member|guest; a project role cannot exceed the person's workspace role",
    ),
    Action(
        "remove_from_project",
        ("project_id", "membership_id"),
        note="deactivates the membership; keep the membership_id from when the member was added",
        destructive=True,
    ),
)

FOOTER = (
    "role accepts admin|member|guest (20/15/5). The fork's public API never "
    "exposes membership ids, so change_project_role and remove_from_project need "
    "the membership_id from the add_to_project response or the caller's records; "
    "a user_id alone is not enough."
)

LEGACY: dict[str, str] = {}


def _role_value(role: Any) -> int | None | str:
    """Map a role name or integer to its DRF value, or return an error string."""
    if role in ("", None):
        return None
    if isinstance(role, bool):
        return "Error: role must be one of: admin, member, guest (20/15/5)."
    if isinstance(role, int):
        if role in ROLE_VALUES.values():
            return role
    elif isinstance(role, str):
        if role in ROLE_VALUES:
            return ROLE_VALUES[role]
        if role in {"20", "15", "5"}:
            return int(role)
    return "Error: role must be one of: admin, member, guest (20/15/5)."


def _membership(row: Any) -> dict | Any:
    """Normalize Django's {id, member, role} to {membership_id, user_id, role}."""
    if isinstance(row, dict) and "id" in row and "member" in row:
        return {"membership_id": row["id"], "user_id": row["member"], "role": row.get("role")}
    return row


def _list_page(api: ForkAPI, project_id: str, cursor: str, per_page: int) -> dict | Any:
    params: dict = {}
    if cursor:
        params["cursor"] = cursor
    if per_page:
        params["per_page"] = per_page
    page = api.request("GET", (*api.project(project_id), "project-members-lite"), params=params or None)
    if isinstance(page, dict) and isinstance(page.get("results"), list):
        mapped = [
            {"user_id": row.get("id"), "role": row.get("role"), "is_active": row.get("is_active")}
            for row in page["results"]
            if isinstance(row, dict)
        ]
        return {**page, "results": mapped}
    return page


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Project members on the fork v1 API.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def member(
        action: Literal[
            "list_project",
            "retrieve_project",
            "add_to_project",
            "change_project_role",
            "remove_from_project",
        ],
        project_id: str = "",
        membership_id: str = "",
        user_id: str = "",
        role: str = "",
        cursor: str = "",
        per_page: int = 0,
    ) -> Any:
        api = get_fork_api()

        if action == "list_project":
            if error := needs(action, project_id=project_id):
                return error
            return _list_page(api, project_id, cursor, per_page)

        if action == "retrieve_project":
            if error := needs(action, project_id=project_id, membership_id=membership_id):
                return error
            return api.request("GET", (*api.project(project_id), "members", membership_id))

        if action == "add_to_project":
            if error := needs(action, project_id=project_id, user_id=user_id):
                return error
            parsed = _role_value(role)
            if isinstance(parsed, str):
                return parsed
            body = {"member": user_id, "role": ROLE_VALUES["member"] if parsed is None else parsed}
            return _membership(api.request("POST", (*api.project(project_id), "members"), body=body))

        if action == "change_project_role":
            if error := needs(action, project_id=project_id, membership_id=membership_id):
                return error
            if not role:
                return missing(action, "role")
            parsed = _role_value(role)
            if isinstance(parsed, str):
                return parsed
            return _membership(
                api.request("PATCH", (*api.project(project_id), "members", membership_id), body={"role": parsed})
            )

        if error := needs(action, project_id=project_id):
            return error
        if not membership_id:
            if user_id:
                return (
                    "Error: remove_from_project needs the membership_id, not the user_id. "
                    "The fork's public list never exposes membership ids; use the "
                    "membership_id from when the member was added."
                )
            return missing(action, "membership_id")
        api.request("DELETE", (*api.project(project_id), "members", membership_id))
        return None
