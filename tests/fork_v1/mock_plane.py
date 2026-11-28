"""A controlled mock of the Plane fork REST API and its object storage.

Serves real HTTP on a loopback socket so the packaged MCP server child
processes talk to it over the network exactly as they would to a Django stand.
The mock is stateful but fully controlled by the test: seeded project data,
deterministic pagination, and a request log for phase-order and credential
leak assertions. It is not a stand-in for the real live acceptance -- it makes
the wire regression locally runnable.

Endpoint shapes follow the fork v1 contract used by `plane_mcp.fork_v1`:
`/api/v1/workspaces/{slug}/projects/{project_id}/...` for project resources,
`/api/v1/workspaces/{slug}/assets/` and `/api/v1/assets/user-assets/` for
files, and `/api/v1/users/me/` for PAT validation. Every API request must
carry the configured `X-Api-Key`; storage requests must carry no credentials.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

MIRROR_TYPES = {
    "blocking": "blocked_by",
    "blocked_by": "blocking",
    "duplicate": "duplicate",
    "relates_to": "relates_to",
    "start_before": "start_after",
    "start_after": "start_before",
    "finish_before": "finish_after",
    "finish_after": "finish_before",
}

PAGE_DEFAULT_PER_PAGE = 100


def parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], dict[str, Any]]:
    """Split a multipart/form-data body into (form fields, file part)."""
    boundary = content_type.split("boundary=")[1].strip().strip('"').encode()
    fields: dict[str, str] = {}
    file_part: dict[str, Any] = {}
    for chunk in body.split(b"--" + boundary):
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        if not chunk or chunk == b"--":
            continue
        head, _, tail = chunk.partition(b"\r\n\r\n")
        header_text = head.decode()
        name = re.search(r'name="([^"]+)"', header_text).group(1)
        filename = re.search(r'filename="([^"]+)"', header_text)
        if filename:
            mime = re.search(r"Content-Type: ([^\r\n]+)", header_text)
            file_part = {
                "name": name,
                "filename": filename.group(1),
                "mime": mime.group(1) if mime else "",
                "bytes": tail,
            }
        else:
            fields[name] = tail.decode()
    return fields, file_part


class RecordedRequest:
    """One HTTP request observed by the mock (API or storage)."""

    def __init__(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], body: bytes) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.body = body
        try:
            self.json = json.loads(body) if body else None
        except ValueError:
            self.json = None

    @property
    def is_storage(self) -> bool:
        return self.path.startswith("/storage/")

    def __repr__(self) -> str:
        return f"<RecordedRequest {self.method} {self.path}>"


class MockPlane:
    """In-memory Plane fork API plus object storage on one loopback port."""

    def __init__(self) -> None:
        self.api_key = "mock-plane-api-key"
        self.workspace_slug = "mock-workspace"
        self.project_id = str(uuid.uuid4())
        self.project_name = "Mock Project"
        self.project_identifier = "MOCK"

        self.states: list[dict[str, Any]] = []
        self.work_items: list[dict[str, Any]] = []
        self.members: list[dict[str, Any]] = []
        self.relations: dict[str, list[dict[str, Any]]] = {}
        self.intake: list[dict[str, Any]] = []
        self.assets: dict[str, dict[str, Any]] = {}
        self.storage_objects: dict[str, bytes] = {}
        self.requests: list[RecordedRequest] = []

        # Controlled failure toggles for negative wire cases.
        self.intake_ignores_patch = False

        self._seed()

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ setup

    def _seed(self) -> None:
        """Default project states, including the name-collision decoy.

        A state named "Hold" lives in the `started` group: name matching must
        never select it for `state_group='hold'`.
        """
        for name, group, default in (
            ("Backlog", "backlog", True),
            ("Unstarted", "unstarted", False),
            ("Started", "started", False),
            ("Hold", "started", False),
            ("Done", "completed", False),
            ("Cancelled", "cancelled", False),
        ):
            self.states.append(self._new_state(name=name, group=group, default=default, color="#64748B"))
        # One work item parked in the decoy "Hold"-named state (group started).
        self.work_items.append(
            {
                "id": str(uuid.uuid4()),
                "name": "Decoy parked in a state named Hold",
                "description_html": "",
                "priority": "low",
                "state": self.states[3]["id"],
                "assignees": [],
                "labels": [],
                "start_date": None,
                "target_date": None,
            }
        )

    def _new_state(self, name: str, group: str, default: bool, color: str) -> dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "name": name,
            "color": color,
            "description": "",
            "group": group,
            "sequence": len(self.states),
            "default": default,
            "external_source": None,
            "external_id": None,
        }

    # ---------------------------------------------------------------- network

    @property
    def origin(self) -> str:
        if self._server is None:
            raise RuntimeError("MockPlane is not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def base_url(self) -> str:
        return self.origin

    @property
    def storage_origin(self) -> str:
        return self.origin

    def start(self) -> None:
        plane = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # noqa: ARG002 - silence stderr chatter
                pass

            def _record(self, body: bytes) -> RecordedRequest:
                parsed = urlparse(self.path)
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                request = RecordedRequest(self.command, parsed.path, query, dict(self.headers), body)
                plane.requests.append(request)
                return request

            def _send_json(self, status: int, payload: Any) -> None:
                content = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def _send_bytes(self, status: int, payload: bytes, content_type: str = "application/octet-stream") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def _dispatch(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                request = self._record(body)
                try:
                    status, payload = plane.dispatch(request)
                except Exception as exc:  # pragma: no cover - mock bug surfacing
                    status, payload = 500, {"detail": f"mock failure: {exc!r}"}
                if status == 204:
                    self._send_bytes(204, b"")
                elif isinstance(payload, bytes):
                    self._send_bytes(status, payload)
                else:
                    self._send_json(status, payload)

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def do_PATCH(self) -> None:
                self._dispatch()

            def do_DELETE(self) -> None:
                self._dispatch()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # --------------------------------------------------------------- dispatch

    def dispatch(self, request: RecordedRequest) -> tuple[int, Any]:
        path = request.path
        if path.startswith("/storage/"):
            return self._storage(request)

        if request.headers.get("x-api-key") != self.api_key:
            return 401, {"detail": "Invalid API key."}

        if path == "/api/v1/users/me/":
            return 200, {
                "id": "mock-operator-user",
                "display_name": "Mock Operator",
                "first_name": "Mock",
                "last_name": "Operator",
                "email": "operator@example.test",
                "avatar_url": None,
            }

        project = re.match(
            r"^/api/v1/workspaces/([^/]+)/projects/([^/]+)/(.*)$",
            path,
        )
        if project:
            slug, project_id, rest = project.groups()
            if slug != self.workspace_slug or project_id != self.project_id:
                return 404, {"detail": "Not found."}
            return self._project_resource(request, rest)

        workspace = re.match(r"^/api/v1/workspaces/([^/]+)/assets/(.*)$", path)
        if workspace:
            slug, rest = workspace.groups()
            if slug != self.workspace_slug:
                return 404, {"detail": "Not found."}
            return self._generic_asset(request, rest)

        if re.match(r"^/api/v1/assets/user-assets/?(.*)$", path):
            rest = path[len("/api/v1/assets/user-assets/") :]
            return self._user_asset(request, rest)

        return 404, {"detail": "Not found."}

    def _storage(self, request: RecordedRequest) -> tuple[int, Any]:
        if request.method == "POST" and request.path == "/storage/upload":
            forbidden = [name for name in ("x-api-key", "authorization", "cookie") if name in request.headers]
            if forbidden:
                return 403, {"detail": f"storage must not receive credentials ({', '.join(forbidden)})"}
            content_type = request.headers.get("content-type", "")
            if "multipart/form-data" not in content_type:
                return 400, {"detail": "expected multipart/form-data"}
            fields, file_part = parse_multipart(request.body, content_type)
            key = fields.get("key", "")
            if not key:
                return 400, {"detail": "missing upload key"}
            if "x-amz-signature" not in fields:
                return 400, {"detail": "missing signing fields"}
            if file_part.get("bytes") is None:
                return 400, {"detail": "missing file"}
            self.storage_objects[key] = file_part["bytes"]
            return 204, None

        if request.method == "GET" and request.path.startswith("/storage/obj/"):
            key = request.path[len("/storage/obj/") :]
            if key not in self.storage_objects:
                return 404, {"detail": "NoSuchKey"}
            return 200, self.storage_objects[key]

        return 404, {"detail": "Not found."}

    # -------------------------------------------------------------- resources

    def _project_resource(self, request: RecordedRequest, rest: str) -> tuple[int, Any]:
        segments = [segment for segment in rest.split("/") if segment]
        method = request.method

        if segments == ["states"]:
            if method == "GET":
                return 200, self._page(self.states, request.query)
            if method == "POST":
                record = self._new_state(
                    name=request.json.get("name", ""),
                    group=request.json.get("group", "backlog"),
                    default=bool(request.json.get("default", False)),
                    color=request.json.get("color", "#64748B"),
                )
                for field in ("description", "external_source", "external_id"):
                    if request.json.get(field):
                        record[field] = request.json[field]
                if request.json.get("sequence") is not None:
                    record["sequence"] = request.json["sequence"]
                self.states.append(record)
                return 201, record

        state_detail = re.match(r"^states/([^/]+)$", "/".join(segments))
        if state_detail:
            state_id = state_detail.group(1)
            state = next((row for row in self.states if row["id"] == state_id), None)
            if state is None:
                return 404, {"detail": "Not found."}
            if method == "GET":
                return 200, state
            if method == "PATCH":
                for field in ("name", "color", "description", "group"):
                    if field in request.json:
                        state[field] = request.json[field]
                if "sequence" in request.json:
                    state["sequence"] = request.json["sequence"]
                if "default" in request.json:
                    state["default"] = request.json["default"]
                return 200, state
            if method == "DELETE":
                if any(item["state"] == state_id for item in self.work_items):
                    return 409, {"detail": "State has work items and cannot be deleted."}
                self.states.remove(state)
                return 204, None

        if segments == ["work-items"]:
            if method == "GET":
                serialized = [self._work_item_read(item) for item in self.work_items]
                return 200, self._page(serialized, request.query)
            if method == "POST":
                item = {
                    "id": str(uuid.uuid4()),
                    "name": request.json.get("name", ""),
                    "description_html": request.json.get("description_html", ""),
                    "priority": request.json.get("priority", "none"),
                    "state": request.json.get("state") or self._default_state_id(),
                    "assignees": request.json.get("assignees", []),
                    "labels": request.json.get("labels", []),
                    "start_date": request.json.get("start_date"),
                    "target_date": request.json.get("target_date"),
                }
                self.work_items.append(item)
                return 201, self._work_item_write(item)

        workitem_detail = re.match(r"^work-items/([^/]+)$", "/".join(segments))
        if workitem_detail:
            item = next((row for row in self.work_items if row["id"] == workitem_detail.group(1)), None)
            if item is None:
                return 404, {"detail": "Not found."}
            if method == "GET":
                return 200, self._work_item_read(item)
            if method == "PATCH":
                for field in ("name", "description_html", "priority", "start_date", "target_date"):
                    if field in request.json:
                        item[field] = request.json[field]
                if "state" in request.json:
                    item["state"] = request.json["state"]
                if "assignees" in request.json:
                    item["assignees"] = request.json["assignees"]
                if "labels" in request.json:
                    item["labels"] = request.json["labels"]
                return 200, self._work_item_write(item)
            if method == "DELETE":
                self.work_items.remove(item)
                self.relations.pop(item["id"], None)
                for rows in self.relations.values():
                    rows[:] = [row for row in rows if row["issue"] != item["id"]]
                return 204, None

        relations = re.match(r"^work-items/([^/]+)/relations$", "/".join(segments))
        if relations:
            workitem_id = relations.group(1)
            if method == "GET":
                grouped = {kind: [] for kind in MIRROR_TYPES}
                for row in self.relations.get(workitem_id, []):
                    grouped[row["relation_type"]].append(self._relation_read(row))
                return 200, grouped
            if method == "POST":
                kind = request.json.get("relation_type", "")
                if kind not in MIRROR_TYPES:
                    return 400, {"detail": f"Unknown relation type {kind}."}
                created = []
                for target in request.json.get("issues", []):
                    row = {
                        "id": str(uuid.uuid4()),
                        "relation_type": kind,
                        "issue": target,
                        "project_id": self.project_id,
                    }
                    self.relations.setdefault(workitem_id, []).append(row)
                    mirror = {
                        "id": str(uuid.uuid4()),
                        "relation_type": MIRROR_TYPES[kind],
                        "issue": workitem_id,
                        "project_id": self.project_id,
                    }
                    self.relations.setdefault(target, []).append(mirror)
                    created.append(
                        {
                            "id": row["id"],
                            "relation_type": kind,
                            "issue": target,
                            "project_id": self.project_id,
                        }
                    )
                return 201, created

        if segments == ["project-members-lite"] and method == "GET":
            rows = [
                {"id": row["member"], "role": row["role"], "is_active": row["is_active"]}
                for row in self.members
                if row["is_active"]
            ]
            return 200, self._page(rows, request.query)

        if segments == ["members"] and method == "POST":
            record = {
                "id": str(uuid.uuid4()),
                "member": request.json.get("member", ""),
                "role": request.json.get("role", 15),
                "is_active": True,
            }
            self.members.append(record)
            return 201, {"id": record["id"], "member": record["member"], "role": record["role"]}

        member_detail = re.match(r"^members/([^/]+)$", "/".join(segments))
        if member_detail:
            record = next((row for row in self.members if row["id"] == member_detail.group(1)), None)
            if record is None:
                return 404, {"detail": "Not found."}
            if method == "GET":
                # The fork's detail route reports the person's profile, not the role.
                return 200, {
                    "id": record["member"],
                    "first_name": "Test",
                    "last_name": "User",
                    "display_name": "test-user",
                    "avatar_url": None,
                }
            if method == "PATCH":
                if "role" in request.json:
                    record["role"] = request.json["role"]
                return 200, {"id": record["id"], "member": record["member"], "role": record["role"]}
            if method == "DELETE":
                record["is_active"] = False
                self.members.remove(record)
                return 204, None

        if segments == ["summary"] and method == "GET":
            all_counts = {
                "members": len(self.members),
                "states": len(self.states),
                "labels": 0,
                "cycles": 0,
                "modules": 0,
                "issues": len(self.work_items),
                "intakes": len(self.intake),
                "pages": 0,
            }
            fields = request.query.get("fields")
            counts = {name: all_counts[name] for name in fields.split(",")} if fields else all_counts
            return 200, {
                "id": self.project_id,
                "name": self.project_name,
                "identifier": self.project_identifier,
                "counts": counts,
            }

        if segments == ["intake-issues"]:
            if method == "GET":
                return 200, self._page([self._intake_read(row) for row in self.intake], request.query)
            if method == "POST":
                issue_body = request.json.get("issue", {})
                item = {
                    "id": str(uuid.uuid4()),
                    "name": issue_body.get("name", ""),
                    "description_html": issue_body.get("description_html", ""),
                    "priority": issue_body.get("priority", "none"),
                    "state": self._default_state_id(),
                    "assignees": [],
                    "labels": [],
                    "start_date": None,
                    "target_date": None,
                }
                self.work_items.append(item)
                record = {
                    "id": str(uuid.uuid4()),
                    "issue": item["id"],
                    "status": -2,
                    "snoozed_till": None,
                    "duplicate_to": None,
                    "source": None,
                    "source_email": None,
                }
                self.intake.append(record)
                return 201, self._intake_read(record)

        intake_detail = re.match(r"^intake-issues/([^/]+)$", "/".join(segments))
        if intake_detail:
            # Detail is addressed by the underlying issue (work item) UUID.
            record = next((row for row in self.intake if row["issue"] == intake_detail.group(1)), None)
            if record is None:
                return 404, {"detail": "Not found."}
            if method == "GET":
                return 200, self._intake_read(record)
            if method == "PATCH":
                if not self.intake_ignores_patch:
                    issue_data = request.json.get("issue")
                    if issue_data:
                        item = next(row for row in self.work_items if row["id"] == record["issue"])
                        for field in ("name", "description_html", "priority"):
                            if field in issue_data:
                                item[field] = issue_data[field]
                    for field in ("status", "duplicate_to", "source", "source_email"):
                        if field in request.json:
                            record[field] = request.json[field]
                    if "snoozed_till" in request.json:
                        # Django normalises snooze to the start of the day in the
                        # project timezone; the mock floors to UTC midnight.
                        record["snoozed_till"] = request.json["snoozed_till"][:10] + "T00:00:00Z"
                return 200, self._intake_read(record)
            if method == "DELETE":
                self.intake.remove(record)
                self.work_items = [row for row in self.work_items if row["id"] != record["issue"]]
                return 204, None

        return 404, {"detail": "Not found."}

    def _generic_asset(self, request: RecordedRequest, rest: str) -> tuple[int, Any]:
        method = request.method
        if rest == "" and method == "POST":
            record = self._register_asset(request.json, entity_type=None)
            return 201, self._asset_register_response(record)

        detail = re.match(r"^([^/]+)/?$", rest)
        if detail:
            record = self.assets.get(detail.group(1))
            if record is None:
                return 404, {"detail": "Not found."}
            if method == "GET":
                return 200, {
                    "asset_url": f"{self.storage_origin}/storage/obj/{record['storage_key']}",
                    "asset_id": record["asset_id"],
                    "asset_name": record["name"],
                    "asset_type": record["type"],
                }
            if method == "PATCH":
                record["confirmed"] = True
                return 200, {}

        return 404, {"detail": "Not found."}

    def _user_asset(self, request: RecordedRequest, rest: str) -> tuple[int, Any]:
        method = request.method
        if rest == "" and method == "POST":
            record = self._register_asset(request.json, entity_type=request.json.get("entity_type"))
            return 201, self._asset_register_response(record)

        detail = re.match(r"^([^/]+)/?$", rest)
        if detail:
            record = self.assets.get(detail.group(1))
            if record is None:
                return 404, {"detail": "Not found."}
            if method == "PATCH":
                record["confirmed"] = True
                return 200, {}
            if method == "DELETE":
                del self.assets[record["asset_id"]]
                self.storage_objects.pop(record["storage_key"], None)
                return 204, None

        return 404, {"detail": "Not found."}

    # -------------------------------------------------------------- utilities

    def _default_state_id(self) -> str:
        for state in self.states:
            if state["default"]:
                return state["id"]
        return self.states[0]["id"]

    def _work_item_read(self, item: dict[str, Any]) -> dict[str, Any]:
        state = next(row for row in self.states if row["id"] == item["state"])
        return {
            **item,
            "state": {"id": state["id"], "name": state["name"], "color": state["color"], "group": state["group"]},
        }

    def _work_item_write(self, item: dict[str, Any]) -> dict[str, Any]:
        # Writes echo the record with the bare state UUID.
        return dict(item)

    def _relation_read(self, row: dict[str, Any]) -> dict[str, Any]:
        target = next((item for item in self.work_items if item["id"] == row["issue"]), None)
        state = None
        if target is not None:
            state_ref = self._work_item_read(target)["state"]
            state = {"id": state_ref["id"], "name": state_ref["name"], "group": state_ref["group"]}
        return {"project_id": row["project_id"], "issue_id": row["issue"], "state": state}

    def _intake_read(self, record: dict[str, Any]) -> dict[str, Any]:
        item = next(row for row in self.work_items if row["id"] == record["issue"])
        return {**record, "issue_detail": self._work_item_read(item)}

    def _register_asset(self, body: dict[str, Any], entity_type: str | None) -> dict[str, Any]:
        asset_id = str(uuid.uuid4())
        name = body.get("name", "")
        record = {
            "asset_id": asset_id,
            "name": name,
            "type": body.get("type", ""),
            "size": body.get("size", 0),
            "entity_type": entity_type,
            "storage_key": f"uploads/{asset_id}/{name}",
            "confirmed": False,
        }
        self.assets[asset_id] = record
        return record

    def _asset_register_response(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "asset_id": record["asset_id"],
            "name": record["name"],
            "type": record["type"],
            "size": record["size"],
            "upload_data": {
                "url": f"{self.storage_origin}/storage/upload",
                "fields": {
                    "key": record["storage_key"],
                    "policy": "mock-policy",
                    "x-amz-algorithm": "AWS4-HMAC-SHA256",
                    "x-amz-credential": "mock-credential",
                    "x-amz-date": "20261128T000000Z",
                    "x-amz-signature": "mock-signature",
                },
            },
        }

    def _page(self, items: list[Any], query: dict[str, str]) -> dict[str, Any]:
        try:
            per_page = int(query.get("per_page") or PAGE_DEFAULT_PER_PAGE)
        except ValueError:
            per_page = PAGE_DEFAULT_PER_PAGE
        cursor = query.get("cursor") or ""
        offset = int(base64.urlsafe_b64decode(cursor.encode()).decode()) if cursor else 0
        results = items[offset : offset + per_page]
        has_more = offset + per_page < len(items)
        return {
            "next_cursor": base64.urlsafe_b64encode(str(offset + per_page).encode()).decode() if has_more else None,
            "next_page_results": has_more,
            "total_pages": max(1, (len(items) + per_page - 1) // per_page),
            "total_results": len(items),
            "per_page": per_page,
            "results": results,
        }

    # --------------------------------------------------------- test utilities

    def requests_to(self, predicate: Callable[[RecordedRequest], bool]) -> list[RecordedRequest]:
        return [request for request in self.requests if predicate(request)]

    @property
    def api_requests(self) -> list[RecordedRequest]:
        return [request for request in self.requests if not request.is_storage]

    @property
    def storage_requests(self) -> list[RecordedRequest]:
        return [request for request in self.requests if request.is_storage]
