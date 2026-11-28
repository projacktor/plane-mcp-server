"""Live acceptance smoke for Plane Fork v1 against a disposable stand.

This module is fail closed. The destructive smoke runs only when every one of
these holds:

- PLANE_FORK_LIVE is set to exactly ``1`` (any other value is refused, never
  guessed at);
- PLANE_FORK_LIVE_CONFIRM_DISPOSABLE is exactly ``DISPOSABLE``, an explicit
  acknowledgement that the target is a throwaway stand whose data may be
  destroyed;
- PLANE_FORK_LIVE_BASE_URL explicitly names the stand on a loopback host.
  There is no fallback to PLANE_BASE_URL, to the public default, or to a stale
  PLANE_INTERNAL_BASE_URL -- if that variable is set at all, the smoke refuses;
- PLANE_FORK_LIVE_WORKSPACE, PLANE_FORK_LIVE_PROJECT_ID and
  PLANE_FORK_LIVE_TEST_USER_ID name the expected workspace and project (which
  the smoke verifies against the stand's own responses) and the disposable
  test user;
- PLANE_FORK_LIVE_API_KEY and PLANE_FORK_LIVE_STORAGE_ORIGINS carry the
  stand's PAT (from the environment only -- never from repository files) and
  its loopback storage origin(s).

With PLANE_FORK_LIVE absent the smoke is skipped; with it set and the gate
unmet, the smoke FAILS listing every unmet requirement by variable name --
values are never echoed into messages, logs or reports.

The smoke itself drives the packaged wheel: built, installed into a clean
venv outside the source tree, and run as a child process speaking real MCP
over stdio and real streamable HTTP (PAT header matrix: missing, wrong,
missing workspace header, success). All seven tools, the six workflows,
result decoding, the cursor walk across empty filtered pages, snooze
verification and byte-exact downloads are exercised. Credential hygiene is
asserted: the PAT never appears in the captured child logs.

Real live acceptance is not replaced by the offline wire regression in
test_wire.py, and the browser end-to-end run is a separate dependent task.
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests

from tests.fork_v1.wire_harness import (
    HttpServerChild,
    PackagedServer,
    StdioWire,
    ToolCallError,
    assert_no_secret_in_logs,
    fork_env,
    free_port,
    http_call,
    http_tool_names,
)

EXPECTED_TOOLS = {"state", "workitem", "member", "workitem_relation", "project", "intake", "asset"}

LIVE_FLAG = "PLANE_FORK_LIVE"
CONFIRM_VAR = "PLANE_FORK_LIVE_CONFIRM_DISPOSABLE"
CONFIRM_VALUE = "DISPOSABLE"
BASE_URL_VAR = "PLANE_FORK_LIVE_BASE_URL"
API_KEY_VAR = "PLANE_FORK_LIVE_API_KEY"
WORKSPACE_VAR = "PLANE_FORK_LIVE_WORKSPACE"
PROJECT_VAR = "PLANE_FORK_LIVE_PROJECT_ID"
USER_VAR = "PLANE_FORK_LIVE_TEST_USER_ID"
STORAGE_VAR = "PLANE_FORK_LIVE_STORAGE_ORIGINS"

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class LiveGateError(Exception):
    """The live gate refused to open. Messages name variables, never values."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


@dataclass(frozen=True)
class LiveConfig:
    base_url: str
    api_key: str
    workspace_slug: str
    project_id: str
    test_user_id: str
    storage_origins: str


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().strip("[]")
    return host == "localhost" or host.startswith("127.") or host == "::1" or host == "0:0:0:0:0:0:0:1"


def _is_loopback_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and _is_loopback(parsed.hostname)


def load_live_config(env: Mapping[str, str]) -> LiveConfig | None:
    """Resolve the live smoke configuration, fail closed.

    Returns None when the smoke was not requested at all. Raises
    LiveGateError listing every unmet requirement when it was requested but
    the configuration cannot be trusted. Never falls back to ambient
    variables: each value must be explicit.
    """
    flag = env.get(LIVE_FLAG) or ""
    if flag == "":
        return None

    problems: list[str] = []
    if flag != "1":
        problems.append(f"{LIVE_FLAG} must be exactly '1'; any other value is refused, never guessed at")

    if (env.get(CONFIRM_VAR) or "") != CONFIRM_VALUE:
        problems.append(f"{CONFIRM_VAR} must be exactly {CONFIRM_VALUE} to confirm the target is a disposable stand")

    if (env.get("PLANE_INTERNAL_BASE_URL") or "").strip():
        problems.append(
            "PLANE_INTERNAL_BASE_URL is set; the live smoke refuses stale internal base URLs -- "
            f"unset it and point {BASE_URL_VAR} at the disposable stand"
        )

    base_url = (env.get(BASE_URL_VAR) or "").strip().rstrip("/")
    if not base_url:
        problems.append(f"{BASE_URL_VAR} must name the disposable stand explicitly (loopback URL, no fallback)")
    elif not _is_loopback_http_url(base_url):
        problems.append(f"{BASE_URL_VAR} must be an http(s) loopback URL of the disposable stand")

    workspace = (env.get(WORKSPACE_VAR) or "").strip()
    if not workspace or "/" in workspace or "\\" in workspace:
        problems.append(f"{WORKSPACE_VAR} must be the expected workspace slug of the disposable stand")

    project_raw = (env.get(PROJECT_VAR) or "").strip()
    try:
        project_id = str(uuid.UUID(project_raw))
    except ValueError:
        project_id = ""
        problems.append(f"{PROJECT_VAR} must be the expected project UUID of the disposable stand")

    user_raw = (env.get(USER_VAR) or "").strip()
    try:
        test_user_id = str(uuid.UUID(user_raw))
    except ValueError:
        test_user_id = ""
        problems.append(f"{USER_VAR} must be the disposable stand's test user UUID")

    api_key = (env.get(API_KEY_VAR) or "").strip()
    if not api_key:
        problems.append(f"{API_KEY_VAR} must hold the disposable stand's PAT (from the environment only)")

    storage_origins = (env.get(STORAGE_VAR) or "").strip()
    if not storage_origins:
        problems.append(f"{STORAGE_VAR} must list the disposable stand's storage origin(s)")
    else:
        for entry in storage_origins.split(","):
            entry = entry.strip()
            if entry and not _is_loopback_http_url(entry if "://" in entry else f"https://{entry}"):
                problems.append(f"{STORAGE_VAR} entries must be loopback http(s) origins of the disposable stand")
                break

    if problems:
        raise LiveGateError(problems)

    return LiveConfig(
        base_url=base_url,
        api_key=api_key,
        workspace_slug=workspace,
        project_id=project_id,
        test_user_id=test_user_id,
        storage_origins=storage_origins,
    )


def _require_live_config() -> LiveConfig:
    try:
        config = load_live_config(os.environ)
    except LiveGateError as exc:
        pytest.fail(
            "the live smoke is enabled but its fail-closed gate refuses to run:\n- " + "\n- ".join(exc.problems),
            pytrace=False,
        )
    if config is None:
        pytest.skip(f"live smoke not requested: set {LIVE_FLAG}=1 and the {BASE_URL_VAR}/stand variables to run it")
    return config


# ------------------------------------------------------------- gate (offline)


def _valid_env() -> dict[str, str]:
    return {
        LIVE_FLAG: "1",
        CONFIRM_VAR: CONFIRM_VALUE,
        BASE_URL_VAR: "http://127.0.0.1:8000",
        API_KEY_VAR: "super-secret-pat",
        WORKSPACE_VAR: "throwaway",
        PROJECT_VAR: "3b4d6a2c-1f4e-4c2a-9c6b-1d2e3f4a5b6c",
        USER_VAR: "9f8e7d6c-5b4a-4321-8765-4e3d2c1b0a9f",
        STORAGE_VAR: "http://127.0.0.1:9000",
    }


def test_gate_skips_when_not_requested() -> None:
    assert load_live_config({}) is None
    assert load_live_config({LIVE_FLAG: ""}) is None


def test_gate_refuses_any_flag_other_than_one() -> None:
    for value in ("true", "yes", "0", "2", "1 ", "1\n"):
        env = {**_valid_env(), LIVE_FLAG: value}
        with pytest.raises(LiveGateError) as excinfo:
            load_live_config(env)
        assert any(LIVE_FLAG in problem for problem in excinfo.value.problems)


def test_gate_lists_every_unmet_requirement() -> None:
    with pytest.raises(LiveGateError) as excinfo:
        load_live_config({LIVE_FLAG: "1"})
    problems = "\n".join(excinfo.value.problems)
    for name in (CONFIRM_VAR, BASE_URL_VAR, WORKSPACE_VAR, PROJECT_VAR, USER_VAR, API_KEY_VAR, STORAGE_VAR):
        assert name in problems, f"the refusal must name {name}"


def test_gate_requires_explicit_disposable_confirmation() -> None:
    env = {**_valid_env(), CONFIRM_VAR: "yes"}
    with pytest.raises(LiveGateError) as excinfo:
        load_live_config(env)
    assert any(CONFIRM_VAR in problem for problem in excinfo.value.problems)


def test_gate_refuses_stale_internal_base_url() -> None:
    env = {**_valid_env(), "PLANE_INTERNAL_BASE_URL": "http://127.0.0.1:8000"}
    with pytest.raises(LiveGateError) as excinfo:
        load_live_config(env)
    assert any("PLANE_INTERNAL_BASE_URL" in problem for problem in excinfo.value.problems)


def test_gate_refuses_non_loopback_stand_url() -> None:
    for value in ("https://api.plane.so", "https://plane.example.com", "http://10.0.0.5:8000", "file:///etc/passwd"):
        env = {**_valid_env(), BASE_URL_VAR: value}
        with pytest.raises(LiveGateError):
            load_live_config(env)


def test_gate_never_echoes_secret_values() -> None:
    env = {**_valid_env(), LIVE_FLAG: "0", WORKSPACE_VAR: "", PROJECT_VAR: "not-a-uuid", USER_VAR: ""}
    with pytest.raises(LiveGateError) as excinfo:
        load_live_config(env)
    rendered = "\n".join(excinfo.value.problems)
    assert env[API_KEY_VAR] not in rendered, "refusal messages must never echo the PAT"
    assert "not-a-uuid" not in rendered, "refusal messages must name variables, never values"


def test_gate_accepts_explicit_valid_configuration() -> None:
    config = load_live_config(_valid_env())
    assert config is not None
    assert config.base_url == "http://127.0.0.1:8000"
    assert config.workspace_slug == "throwaway"
    assert config.project_id == _valid_env()[PROJECT_VAR]
    assert config.test_user_id == _valid_env()[USER_VAR]


def test_gate_requires_loopback_storage_origins() -> None:
    env = {**_valid_env(), STORAGE_VAR: "https://s3.example.com"}
    with pytest.raises(LiveGateError) as excinfo:
        load_live_config(env)
    assert any(STORAGE_VAR in problem for problem in excinfo.value.problems)


# ---------------------------------------------------------- smoke: stdio


def test_live_smoke_stdio_six_workflows(packaged: PackagedServer, tmp_path: Path) -> None:
    """Six workflows and all seven tools through the packaged stdio entry point."""
    config = _require_live_config()
    env = fork_env(
        base_url=config.base_url,
        api_key=config.api_key,
        workspace_slug=config.workspace_slug,
        storage_origins=config.storage_origins,
    )
    wire = StdioWire(packaged, env, tmp_path)
    p = config.project_id
    run = uuid.uuid4().hex[:6]
    created_items: list[str] = []
    hold_state_id = ""
    intake_issue_id = ""
    try:
        assert wire.list_tool_names() == EXPECTED_TOOLS

        # Effective identity: the stand must serve the expected project.
        probe = wire.call("project", action="summary", project_id=p, fields=["issues"])
        assert probe["id"] == p, (
            f"the stand answered for project {probe['id']} while {p} was expected; "
            "the effective stand does not match the requested workspace/project"
        )

        # Workflow 1: hold lifecycle (create state -> item -> transition by
        # UUID -> find by group across scan pages -> transition back).
        hold_state = wire.call(
            "state", action="create", project_id=p, name=f"Smoke-Hold-{run}", color="#F59E0B", group="hold"
        )
        hold_state_id = hold_state["id"]

        item_a = wire.call("workitem", action="create", project_id=p, name=f"Smoke Hold A {run}", priority="medium")
        created_items.append(item_a["id"])
        init_state_id = item_a["state"]

        moved = wire.call("workitem", action="update", project_id=p, workitem_id=item_a["id"], state=hold_state_id)
        assert moved["state"] == hold_state_id

        item_plain = wire.call("workitem", action="create", project_id=p, name=f"Smoke Plain {run}", priority="low")
        created_items.append(item_plain["id"])
        item_b = wire.call("workitem", action="create", project_id=p, name=f"Smoke Hold B {run}", priority="low")
        created_items.append(item_b["id"])
        wire.call("workitem", action="update", project_id=p, workitem_id=item_b["id"], state=hold_state_id)

        # Cursor walk across scanning pages, including empty filtered ones.
        matched: list[str] = []
        cursor = ""
        pages = 0
        empty_with_more = 0
        while True:
            pages += 1
            assert pages < 200, "the cursor walk must terminate"
            page = wire.call(
                "workitem",
                action="list",
                project_id=p,
                state_group="hold",
                per_page=1,
                **({"cursor": cursor} if cursor else {}),
            )
            results = page["results"]
            for row in results:
                assert row["state"]["group"] == "hold"
            if not results and page["next_page_results"]:
                empty_with_more += 1
            matched.extend(row["id"] for row in results)
            if not page["next_page_results"]:
                break
            cursor = page["next_cursor"]
            assert cursor
        assert item_a["id"] in matched and item_b["id"] in matched
        assert pages >= 3
        assert empty_with_more >= 1, "the scan must continue past empty filtered pages"

        back = wire.call("workitem", action="update", project_id=p, workitem_id=item_a["id"], state=init_state_id)
        assert back["state"] == init_state_id

        # Decoding: a validation refusal travels as text and decodes as error.
        with pytest.raises(ToolCallError):
            wire.call("workitem", action="create", project_id=p, name="bad", state="x", state_group="hold")

        # Workflow 2: membership round trip on the disposable test user.
        added = wire.call("member", action="add_to_project", project_id=p, user_id=config.test_user_id, role="member")
        assert added["user_id"] == config.test_user_id
        assert added["role"] == 15
        changed = wire.call(
            "member", action="change_project_role", project_id=p, membership_id=added["membership_id"], role="admin"
        )
        assert changed["role"] == 20
        removed = wire.call("member", action="remove_from_project", project_id=p, membership_id=added["membership_id"])
        assert removed is None, "remove_from_project decodes as None"

        # Workflow 3: relations, read from both sides (backend mirrors).
        created_rel = wire.call(
            "workitem_relation",
            action="create",
            project_id=p,
            workitem_id=item_a["id"],
            relation_type="blocking",
            workitem_ids=[item_plain["id"]],
        )
        assert isinstance(created_rel, list), "relation create decodes as a list"
        side_a = wire.call("workitem_relation", action="list", project_id=p, workitem_id=item_a["id"])
        assert any(row["issue_id"] == item_plain["id"] for row in side_a["blocking"])
        side_plain = wire.call("workitem_relation", action="list", project_id=p, workitem_id=item_plain["id"])
        assert any(row["issue_id"] == item_a["id"] for row in side_plain["blocked_by"])

        # Workflow 4: selective summary counters.
        summary = wire.call("project", action="summary", project_id=p, fields=["issues", "states"])
        assert set(summary["counts"]) == {"issues", "states"}
        assert summary["id"] == p

        # Workflow 5: intake create -> snooze -> verify -> delete.
        intake = wire.call("intake", action="create", project_id=p, name=f"Smoke Intake {run}", priority="urgent")
        intake_issue_id = intake["issue"]
        requested_dt = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        requested = requested_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        snoozed = wire.call(
            "intake",
            action="update",
            project_id=p,
            workitem_id=intake_issue_id,
            status=0,
            snoozed_till=requested,
        )
        assert snoozed["status"] == 0
        returned = datetime.strptime(snoozed["snoozed_till"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        assert timedelta(0) <= requested_dt - returned < timedelta(days=1), "snooze must land on the requested day"
        reread = wire.call("intake", action="retrieve", project_id=p, workitem_id=intake_issue_id)
        assert reread["status"] == 0
        assert reread["snoozed_till"] == snoozed["snoozed_till"]
        deleted_intake = wire.call("intake", action="delete", project_id=p, workitem_id=intake_issue_id)
        assert deleted_intake == {"deleted": True, "workitem_id": intake_issue_id}
        intake_issue_id = ""

        # Workflow 6: files -- exact bytes down the signed link, user avatar.
        payload = f"live-smoke-bytes-{run}".encode()
        uploaded = wire.call(
            "asset",
            action="upload_project",
            project_id=p,
            name=f"smoke-{run}.txt",
            mime_type="text/plain",
            content_base64=base64.b64encode(payload).decode("ascii"),
        )
        link = wire.call("asset", action="download_url", asset_id=uploaded["asset_id"])
        download = requests.get(link["asset_url"], timeout=30)
        assert download.status_code == 200
        assert download.content == payload, "downloaded bytes must match the upload byte for byte"

        user_asset = wire.call(
            "asset",
            action="upload_user",
            entity_type="USER_AVATAR",
            name=f"avatar-{run}.png",
            mime_type="image/png",
            content_base64=base64.b64encode(PNG_1PX).decode("ascii"),
        )
        deleted_asset = wire.call("asset", action="delete_user", asset_id=user_asset["asset_id"])
        assert deleted_asset["deleted"] is True
    finally:
        for item_id in created_items:
            try:
                wire.call("workitem", action="delete", project_id=p, workitem_id=item_id)
            except Exception:
                pass
        if intake_issue_id:
            try:
                wire.call("intake", action="delete", project_id=p, workitem_id=intake_issue_id)
            except Exception:
                pass
        if hold_state_id:
            try:
                wire.call("state", action="delete", project_id=p, state_id=hold_state_id)
            except Exception:
                pass
        logs = wire.read_stderr()
        wire.close()
        assert_no_secret_in_logs(config.api_key, logs)


# ------------------------------------------------- smoke: streamable http PAT


def test_live_smoke_http_pat_matrix(packaged: PackagedServer, tmp_path: Path) -> None:
    """Real network streamable HTTP: missing, wrong and successful PAT headers."""
    config = _require_live_config()
    env = fork_env(
        base_url=config.base_url,
        api_key=config.api_key,
        workspace_slug=config.workspace_slug,
        storage_origins=config.storage_origins,
        http_host="127.0.0.1",
        http_port=free_port(),
    )
    child = HttpServerChild(packaged, env, tmp_path, "127.0.0.1", int(env["PLANE_HTTP_PORT"]))
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "live-probe", "version": "0"},
            },
        }

        missing = requests.post(child.mcp_url, json=init_payload, headers=headers, timeout=30)
        assert missing.status_code == 401, "a request without the PAT must be rejected"

        wrong = requests.post(
            child.mcp_url,
            json=init_payload,
            headers={
                **headers,
                "Authorization": "Bearer wrong-pat-from-the-smoke",
                "x-workspace-slug": config.workspace_slug,
            },
            timeout=30,
        )
        assert wrong.status_code == 401, "a wrong PAT must be rejected"

        no_workspace = requests.post(
            child.mcp_url,
            json=init_payload,
            headers={**headers, "Authorization": f"Bearer {config.api_key}"},
            timeout=30,
        )
        assert no_workspace.status_code == 401, "a valid PAT without the workspace header must be rejected"

        auth = {"Authorization": f"Bearer {config.api_key}", "x-workspace-slug": config.workspace_slug}
        names = asyncio.run(http_tool_names(child.mcp_url, auth))
        assert names == EXPECTED_TOOLS

        summary = asyncio.run(
            http_call(
                child.mcp_url,
                auth,
                "project",
                {"action": "summary", "project_id": config.project_id, "fields": ["issues"]},
            )
        )
        assert summary["id"] == config.project_id
    finally:
        logs = child.read_stderr()
        child.close()
        assert_no_secret_in_logs(config.api_key, logs)
