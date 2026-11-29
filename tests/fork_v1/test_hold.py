"""Contract tests for the fork v1 hold lifecycle: project states and work items.

The hazards pinned here are the ones the fork exists for: the name "Hold" is
taken by a state of another group, a project may hold several valid hold states
at once so a write must never pick one arbitrarily, and a scan page without
matches is not the end of a scan. Writes resolve a state group only when exactly
one state matches -- by group, never by name -- and never create a state to
satisfy a write.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from plane_mcp.fork_v1.state import project_states_in_group
from plane_mcp.fork_v1.transport import ForkAPI

P = "11111111-1111-4111-8111-111111111111"  # project
A = "22222222-2222-4222-8222-222222222222"  # work item
HOLD_ID = "33333333-3333-4333-8333-333333333333"  # Hold-ab123 / hold
HOLD_TWO_ID = "77777777-7777-4777-8777-777777777777"  # Paused / hold
STARTED_ID = "44444444-4444-4444-8444-444444444444"  # Hold / started
ORIG_ID = "55555555-5555-4555-8555-555555555555"  # Todo / unstarted
SCRATCH_ID = "88888888-8888-4888-8888-888888888888"  # Scratch / backlog
OTHER_ID = "99999999-9999-4999-8999-999999999999"  # not in hold
LATER_HOLD_ID = "66666666-6666-4666-8666-666666666666"  # hold work item on page two

STATES_SUFFIX = f"/projects/{P}/states/"
WORKITEMS_SUFFIX = f"/projects/{P}/work-items/"
WORKITEM_DETAIL = f"/projects/{P}/work-items/{A}/"

HOLD_STATE = {"id": HOLD_ID, "name": "Hold-ab123", "color": "#8B5CF6", "group": "hold"}
NAMED_HOLD_STARTED_STATE = {"id": STARTED_ID, "name": "Hold", "color": "#F59E0B", "group": "started"}
ORIG_STATE = {"id": ORIG_ID, "name": "Todo", "color": "#60646C", "group": "unstarted"}


def state_page(results, *, next_cursor="1000:1:0", next_page_results=False):
    """One Django states page: the envelope the fork transport passes through."""
    return {
        "results": results,
        "next_cursor": next_cursor,
        "prev_cursor": "1000:-1:0",
        "next_page_results": next_page_results,
        "prev_page_results": False,
        "count": len(results),
        "total_count": len(results),
        "total_results": len(results),
        "total_pages": 1,
    }


def workitem_page(results, *, next_cursor="1000:1:0", next_page_results=False):
    """One Django work-items page, as it arrives before the group filter."""
    return state_page(results, next_cursor=next_cursor, next_page_results=next_page_results)


def queue_pages(api, method, suffix, pages):
    """Serve `pages` in order to requests whose path ends with `suffix`.

    The router serves a static rule forever, so sequential pages need rules whose
    matcher consumes one queue slot. Rules are consulted last-registered first,
    so the earliest page is registered last.
    """
    served = {"n": 0}

    def matcher(index, data):
        def matches(path):
            if not path.endswith(suffix):
                return False
            if served["n"] == index:
                served["n"] += 1
                return True
            return False

        api.respond(method, matches, data=data)

    for index in range(len(pages) - 1, -1, -1):
        matcher(index, pages[index])


def test_hold_named_collision_resolves_the_group_not_the_name(api, call):
    """state_group='hold' must reach the hold-group state while the name "Hold"
    is occupied by a state of the started group."""
    api.respond("GET", STATES_SUFFIX, data=state_page([NAMED_HOLD_STARTED_STATE, HOLD_STATE]))
    api.respond("PATCH", WORKITEM_DETAIL, data={"id": A, "name": "Ship", "state": HOLD_ID})

    result = call("workitem", "update", project_id=P, workitem_id=A, state_group="hold")

    assert result["state"] == HOLD_ID
    patch = api.requests[-1]
    assert patch.method == "PATCH"
    assert patch.path.endswith(WORKITEM_DETAIL)
    assert patch.body == {"state": HOLD_ID}
    assert api.patch_count == 1


def test_ambiguous_hold_lists_candidates_and_writes_nothing(api, call):
    """Two hold states is an error listing both candidates, with no PATCH sent."""
    api.respond(
        "GET",
        STATES_SUFFIX,
        data=state_page([HOLD_STATE, {"id": HOLD_TWO_ID, "name": "Paused", "color": "#8B5CF6", "group": "hold"}]),
    )

    with pytest.raises(ToolError) as exc:
        call("workitem", "update", project_id=P, workitem_id=A, state_group="hold")

    message = str(exc.value)
    assert "2 states" in message
    assert HOLD_ID in message
    assert HOLD_TWO_ID in message
    assert "Paused" in message
    assert api.patch_count == 0


def test_no_hold_candidate_is_an_error_and_writes_nothing(api, call):
    """Zero hold states is the same refusal: no candidate, no write, no state created.
    The name "Hold" on a started state must not be read as a hold candidate."""
    api.respond("GET", STATES_SUFFIX, data=state_page([NAMED_HOLD_STARTED_STATE]))

    with pytest.raises(ToolError) as exc:
        call("workitem", "update", project_id=P, workitem_id=A, state_group="hold")

    assert "0 states" in str(exc.value)
    assert api.patch_count == 0
    assert api.post_count == 0


def test_hold_page_two_an_empty_filtered_page_is_not_the_end(api, call):
    """A scan page without matches keeps the Django cursor: walk on to page two
    where the hold work item lives, and never read the empty page as the end."""
    api.respond("GET", STATES_SUFFIX, data=state_page([HOLD_STATE]))
    queue_pages(
        api,
        "GET",
        WORKITEMS_SUFFIX,
        [
            workitem_page(
                [{"id": OTHER_ID, "name": "Not hold", "state": {**NAMED_HOLD_STARTED_STATE}}],
                next_cursor="1000:1:0",
                next_page_results=True,
            ),
            workitem_page(
                [{"id": LATER_HOLD_ID, "name": "Later hold", "state": {**HOLD_STATE}}],
                next_page_results=False,
            ),
        ],
    )

    first = call("workitem", "list", project_id=P, state_group="hold")
    assert first["results"] == []
    assert first["next_page_results"] is True
    assert first["next_cursor"] == "1000:1:0"

    returned_ids = []
    cursor = first["next_cursor"]
    for _ in range(5):
        page = call("workitem", "list", project_id=P, state_group="hold", cursor=cursor)
        returned_ids += [item["id"] for item in page["results"]]
        if not page["next_page_results"]:
            break
        cursor = page["next_cursor"]

    assert returned_ids == [LATER_HOLD_ID]


def test_hold_roundtrip(api, call):
    """Full state lifecycle, then a work item created by UUID, moved into hold
    and back out to an explicit target, with reads nesting the state object."""
    api.respond("GET", STATES_SUFFIX, data=state_page([ORIG_STATE, HOLD_STATE]))
    api.respond(
        "POST",
        STATES_SUFFIX,
        data={"id": SCRATCH_ID, "name": "Scratch", "color": "#60646C", "group": "backlog", "default": False},
    )
    api.respond(
        "GET",
        lambda path: path.endswith(f"/states/{SCRATCH_ID}/"),
        data={"id": SCRATCH_ID, "name": "Scratch", "color": "#60646C", "group": "backlog", "default": False},
    )
    api.respond(
        "PATCH",
        lambda path: path.endswith(f"/states/{SCRATCH_ID}/"),
        data={"id": SCRATCH_ID, "name": "Scratch-renamed", "color": "#60646C", "group": "backlog", "default": False},
    )
    api.respond("DELETE", lambda path: path.endswith(f"/states/{SCRATCH_ID}/"), data=None, status_code=204)
    api.respond(
        "POST",
        WORKITEMS_SUFFIX,
        data={"id": A, "name": "Ship fork v1", "priority": "medium", "state": ORIG_ID},
    )
    queue_pages(
        api,
        "GET",
        WORKITEM_DETAIL,
        [
            {"id": A, "name": "Ship fork v1", "priority": "medium", "state": dict(ORIG_STATE)},
            {"id": A, "name": "Ship fork v1", "priority": "medium", "state": dict(HOLD_STATE)},
            {"id": A, "name": "Ship fork v1", "priority": "medium", "state": dict(ORIG_STATE)},
        ],
    )
    queue_pages(
        api,
        "PATCH",
        WORKITEM_DETAIL,
        [
            {"id": A, "name": "Ship fork v1", "priority": "medium", "state": HOLD_ID},
            {"id": A, "name": "Ship fork v1", "priority": "medium", "state": ORIG_ID},
        ],
    )

    # state: list, create, retrieve, update, delete
    listed = call("state", "list", project_id=P)
    assert {s["id"] for s in listed["results"]} == {ORIG_ID, HOLD_ID}
    assert "next_page_results" in listed

    created = call("state", "create", project_id=P, name="Scratch", color="#60646C", group="backlog")
    assert created["id"] == SCRATCH_ID

    retrieved_state = call("state", "retrieve", project_id=P, state_id=SCRATCH_ID)
    assert retrieved_state["name"] == "Scratch"

    updated_state = call("state", "update", project_id=P, state_id=SCRATCH_ID, name="Scratch-renamed")
    assert updated_state["name"] == "Scratch-renamed"
    assert api.requests[-1].body == {"name": "Scratch-renamed"}

    assert call("state", "delete", project_id=P, state_id=SCRATCH_ID) is None

    # workitem: create by UUID, retrieve, move to hold, read the nested group, move back
    created_item = call("workitem", "create", project_id=P, name="Ship fork v1", priority="medium", state=ORIG_ID)
    assert created_item["state"] == ORIG_ID
    assert api.requests[-1].body == {"name": "Ship fork v1", "priority": "medium", "state": ORIG_ID}

    item = call("workitem", "retrieve", project_id=P, workitem_id=A)
    assert item["state"]["id"] == ORIG_ID
    assert item["state"]["group"] == "unstarted"
    assert api.requests[-1].params.get("expand") == "state"

    held = call("workitem", "update", project_id=P, workitem_id=A, state_group="hold")
    assert held["state"] == HOLD_ID
    assert api.requests[-1].body == {"state": HOLD_ID}

    item = call("workitem", "retrieve", project_id=P, workitem_id=A)
    assert item["state"]["group"] == "hold"

    # обратный переход: the target is named explicitly, there is no invented unhold
    back = call("workitem", "update", project_id=P, workitem_id=A, state=ORIG_ID)
    assert back["state"] == ORIG_ID
    assert api.requests[-1].body == {"state": ORIG_ID}

    item = call("workitem", "retrieve", project_id=P, workitem_id=A)
    assert item["state"]["group"] == "unstarted"


def test_default_false_and_sequence_zero_are_sent_as_given(api, call):
    """default=False and sequence=0 are real values: they must reach the server."""
    api.respond(
        "POST",
        STATES_SUFFIX,
        data={
            "id": HOLD_ID,
            "name": "Hold-ab123",
            "color": "#8B5CF6",
            "group": "hold",
            "sequence": 0,
            "default": False,
        },
    )

    result = call(
        "state",
        "create",
        project_id=P,
        name="Hold-ab123",
        color="#8B5CF6",
        group="hold",
        default=False,
        sequence=0,
    )

    body = api.requests[-1].body
    assert body["sequence"] == 0
    assert body["default"] is False
    assert body["group"] == "hold"
    assert result["group"] == "hold"


def test_triage_is_never_written(api, call):
    """triage is Plane-owned: create and update refuse it before any request."""
    with pytest.raises(ToolError, match="group must be one of"):
        call("state", "create", project_id=P, name="Sneaky", color="#123456", group="triage")
    assert api.post_count == 0

    with pytest.raises(ToolError, match="group must be one of"):
        call("state", "update", project_id=P, state_id=SCRATCH_ID, group="triage")
    assert api.patch_count == 0


def test_busy_state_cannot_be_deleted(api, call):
    """A state with work items is refused by Django and the refusal surfaces."""
    api.respond(
        "DELETE",
        f"/states/{SCRATCH_ID}/",
        data={"error": "The state is not empty, only empty states can be deleted"},
        status_code=400,
    )

    with pytest.raises(ToolError, match="not empty"):
        call("state", "delete", project_id=P, state_id=SCRATCH_ID)


def test_state_and_state_group_are_mutually_exclusive_on_write(api, call):
    """A write names one target: state=<UUID> or state_group=<group>, never both."""
    with pytest.raises(ToolError, match="mutually exclusive"):
        call("workitem", "update", project_id=P, workitem_id=A, state=ORIG_ID, state_group="hold")
    assert api.patch_count == 0

    with pytest.raises(ToolError, match="mutually exclusive"):
        call("workitem", "create", project_id=P, name="Ship", state=ORIG_ID, state_group="hold")
    assert api.post_count == 0


def test_state_group_scan_walks_every_page_matching_group_not_name(api):
    """The scan follows all state pages and matches on group, never on name."""
    fork = ForkAPI("https://plane.test", "test-key", "test-workspace")
    queue_pages(
        api,
        "GET",
        STATES_SUFFIX,
        [
            state_page([NAMED_HOLD_STARTED_STATE], next_cursor="1000:1:0", next_page_results=True),
            state_page([HOLD_STATE]),
        ],
    )

    found = project_states_in_group(fork, P, "hold")

    assert [s["id"] for s in found] == [HOLD_ID]
    assert api.get_count == 2


def test_state_group_scan_creates_nothing_when_the_group_is_absent(api):
    """An absent group yields no candidates and no state is created for it."""
    fork = ForkAPI("https://plane.test", "test-key", "test-workspace")
    api.respond("GET", STATES_SUFFIX, data=state_page([NAMED_HOLD_STARTED_STATE]))

    assert project_states_in_group(fork, P, "hold") == []
    assert api.post_count == 0


def test_state_group_scan_repeating_cursor_is_an_error(api):
    """A cursor that stops advancing aborts the scan: a truncated result is
    never returned as the complete candidate list."""
    fork = ForkAPI("https://plane.test", "test-key", "test-workspace")
    stuck = state_page([HOLD_STATE], next_cursor="1000:1:0", next_page_results=True)
    api.respond("GET", STATES_SUFFIX, data=stuck)

    with pytest.raises(ValueError, match="cursor"):
        project_states_in_group(fork, P, "hold")

    assert api.get_count == 2
