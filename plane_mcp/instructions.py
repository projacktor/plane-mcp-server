"""Server instructions, sent to a client before it lists the tools.

The epic recipe names the tools that do each step, so `test_references.py`
follows every one of them and fails if a name stops resolving.
"""

from __future__ import annotations

SERVER_INSTRUCTIONS = """
## Epics

There are no epic tools — an epic is a work item whose type is named "Epic". Work
items always belong to a project; ask which if one is not named.
1. type = `workitem_type resolve` with project_id and name="Epic" — type.id is the type_id.
2. Create: `workitem create` with project_id, type_id=type.id, name=...
3. List: `workitem list` with project_id and pql='type = "<type id>"'.
4. Read / update / delete / nest: `workitem retrieve` / `workitem update` /
   `workitem delete` by work item id (set parent=<work item id> to nest).
5. List an epic's children: `workitem list` with pql='childOf("<EPIC-IDENTIFIER>")'
   using the epic's human-readable identifier (e.g. "PROJ-12") from `workitem retrieve`.
"""

FORK_V1_SERVER_INSTRUCTIONS = """
## Plane Fork v1

Manage project workflow states, work items, memberships, relations, summaries, intake queue,
and assets on the Plane Fork v1 REST API.

Key workflows:
1. States and Hold transitions:
   - `state` manages project workflow states (group: backlog, unstarted, hold, started, completed, cancelled).
   - `workitem` transitions work items into/out of Hold via explicit state UUID or `state_group="hold"`
     (resolves single state in group; refuses ambiguous candidates).
   - `workitem list` with `state_group` returns scanned pages; walk `next_cursor` while `next_page_results` is true.
2. Memberships:
   - `member list_project` returns each person's user UUID (`user_id`).
   - Mutations (`add_to_project`, `change_project_role`, `remove_from_project`) use the returned `membership_id`.
3. Relations:
   - `workitem_relation` supports 8 built-in types (blocking, blocked_by, duplicate, relates_to, start_before,
     start_after, finish_before, finish_after). Direction is stored and mirrored backend-side.
4. Project Summary:
   - `project summary` returns counts for requested fields (members, states, labels, cycles, modules, issues,
     intakes, pages).
5. Intake:
   - `intake` manages the triage queue. One PATCH update verifies all requested fields and reports applied
     vs unconfirmed fields.
6. Assets:
   - `asset upload_project` uploads project files not bound to a work item; `download_url` generates signed access URLs.
   - `asset upload_user` and `delete_user` manage user avatars and covers.
"""


def get_server_instructions() -> str:
    """Return the server instructions for the active API profile.

    The default (fork-v1) profile gets the fork recipe; the opt-in cloud
    profile gets the cloud one.
    """
    from plane_mcp.client import get_api_profile

    profile = get_api_profile()
    if profile == "fork-v1":
        return FORK_V1_SERVER_INSTRUCTIONS
    return SERVER_INSTRUCTIONS
