"""Tests for fork_v1 profile, transport isolation, credentials, and middleware."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastmcp.server.auth.auth import AccessToken

import plane_mcp.client as client_module
from plane_mcp.client import get_api_profile
from plane_mcp.fork_v1.transport import ForkAPIError, get_fork_api
from plane_mcp.middleware import ValidateActionArguments
from plane_mcp.server import get_oauth_mcp, get_stdio_mcp
from plane_mcp.tools.registry import RESOURCES


def _token(token_str: str, **claims) -> AccessToken:
    return AccessToken(
        token=token_str,
        client_id="test-client",
        scopes=["read", "write"],
        expires_at=int(time.time()) + 3600,
        claims=claims,
    )


def test_two_servers_registered_sequentially(monkeypatch):
    """Register two servers sequentially:
    1. default profile advertises original 33 tools
    2. validation action names match advertised action names for each server
    """
    # 1. Default profile
    monkeypatch.setenv("PLANE_API_PROFILE", "default")
    assert get_api_profile() == "default"
    server_default = get_stdio_mcp()

    default_tools = asyncio.run(server_default.list_tools())
    default_names = {t.name for t in default_tools}
    original_names = {mod.NAME for mod in RESOURCES}
    assert default_names == original_names

    default_validation_actions = set(ValidateActionArguments()._accepted.keys())
    assert default_validation_actions == default_names

    # 2. Fork-v1 profile
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    assert get_api_profile() == "fork-v1"
    server_fork = get_stdio_mcp()

    fork_tools = asyncio.run(server_fork.list_tools())
    fork_advertised_names = {t.name for t in fork_tools}
    assert fork_advertised_names == {
        "state",
        "workitem",
        "member",
        "workitem_relation",
        "project",
        "intake",
        "asset",
    }

    # Action names accepted by validation middleware match advertised tools
    validation = ValidateActionArguments()
    validation_action_names = set(validation._accepted.keys())
    assert validation_action_names == fork_advertised_names


def test_distinct_pat_and_workspace_headers_and_paths(api, monkeypatch):
    """When two PAT and two workspace connections call ForkAPI,
    assert sent_headers == [key_a, key_b] and paths are distinct.
    """
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")

    key_a = "plane_pat_key_alpha"
    key_b = "plane_pat_key_beta"
    slug_a = "workspace-alpha"
    slug_b = "workspace-beta"

    # Connection A
    token_a = _token(key_a, auth_method="api_key_header", workspace_slug=slug_a)
    monkeypatch.setattr(client_module, "get_access_token", lambda: token_a)

    api_a = get_fork_api()
    assert api_a.workspace_slug == slug_a
    api_a.request("GET", ("workspaces", slug_a, "projects"))

    # Connection B
    token_b = _token(key_b, auth_method="api_key_header", workspace_slug=slug_b)
    monkeypatch.setattr(client_module, "get_access_token", lambda: token_b)

    api_b = get_fork_api()
    assert api_b.workspace_slug == slug_b
    api_b.request("GET", ("workspaces", slug_b, "projects"))

    assert len(api.requests) == 2
    sent_headers = [r.headers.get("X-Api-Key") for r in api.requests]
    assert sent_headers == [key_a, key_b]

    path_a = api.requests[0].path
    path_b = api.requests[1].path
    assert path_a != path_b
    assert path_a == f"/api/v1/workspaces/{slug_a}/projects/"
    assert path_b == f"/api/v1/workspaces/{slug_b}/projects/"


def test_stdio_profile_auth(api, monkeypatch):
    """Under stdio (no AccessToken), read credentials from environment."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "stdio-secret-pat")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "stdio-ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    fork_api = get_fork_api()
    assert fork_api.workspace_slug == "stdio-ws"

    fork_api.request("GET", ("workspaces", "stdio-ws"))
    assert len(api.requests) == 1
    assert api.requests[0].headers.get("X-Api-Key") == "stdio-secret-pat"
    assert api.requests[0].path == "/api/v1/workspaces/stdio-ws/"


def test_unknown_profile_raises_startup_error(monkeypatch):
    """Unknown profile value raises startup error."""
    monkeypatch.setenv("PLANE_API_PROFILE", "unknown-profile")
    with pytest.raises(ValueError, match="PLANE_API_PROFILE"):
        get_api_profile()

    with pytest.raises(ValueError, match="PLANE_API_PROFILE"):
        get_stdio_mcp()


def test_refusal_of_oauth_under_fork_v1(monkeypatch):
    """Under fork-v1, OAuth transport and OAuth tokens are refused."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")

    # get_oauth_mcp must refuse fork-v1
    with pytest.raises((ValueError, RuntimeError), match="OAuth"):
        get_oauth_mcp()

    # get_fork_api must refuse OAuth access tokens
    oauth_token = _token("oauth_access_token", auth_method="oauth", workspace_slug="ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: oauth_token)

    with pytest.raises((ValueError, PermissionError), match="OAuth"):
        get_fork_api()


def test_redirects_not_followed_and_raise_error(api, monkeypatch):
    """Redirects (3xx) must not be followed (allow_redirects=False) and must raise ForkAPIError."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    api.respond(
        "GET",
        "/api/v1/workspaces/test-ws/projects/",
        status_code=301,
        headers={"Location": "https://attacker.example.com/api/v1/"},
    )

    fork_api = get_fork_api()
    with pytest.raises(ForkAPIError) as exc_info:
        fork_api.request("GET", ("workspaces", "test-ws", "projects"))

    assert exc_info.value.status_code == 301
    assert "redirect" in str(exc_info.value).lower()


def test_error_403_raises_fork_api_error_with_cleaned_drf_message(api, monkeypatch):
    """403 HTTP error from DRF is cleanly extracted and raised as ForkAPIError."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    api.respond(
        "GET",
        "/api/v1/workspaces/test-ws/projects/",
        data={"detail": "You do not have permission to perform this action."},
        status_code=403,
    )

    fork_api = get_fork_api()
    with pytest.raises(ForkAPIError) as exc_info:
        fork_api.request("GET", ("workspaces", "test-ws", "projects"))

    assert exc_info.value.status_code == 403
    assert "You do not have permission to perform this action." in str(exc_info.value)


def test_empty_204_returns_none_without_json_decode(api, monkeypatch):
    """204 No Content response returns None without json decoding error."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    api.respond("DELETE", "/api/v1/workspaces/test-ws/items/item-1/", data=None, status_code=204)

    fork_api = get_fork_api()
    result = fork_api.request("DELETE", ("workspaces", "test-ws", "items", "item-1"))
    assert result is None
    assert api.delete_count == 1


def test_segments_validation_rejects_urls_and_slashes(monkeypatch):
    """Segments must not accept full URLs or slashes."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-ws")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    fork_api = get_fork_api()

    # Reject full URL
    with pytest.raises(ValueError, match="segment"):
        fork_api.request("GET", ("https://api.plane.so/api/v1/states",))

    # Reject slash in segment
    with pytest.raises(ValueError, match="segment"):
        fork_api.request("GET", ("workspaces/test-ws", "projects"))

    # Reject empty segment
    with pytest.raises(ValueError, match="segment"):
        fork_api.request("GET", ("workspaces", "", "projects"))


def test_project_helper_builds_and_validates_segments(monkeypatch):
    """ForkAPI.project(project_id) builds workspaces/{slug}/projects/{uuid}."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "my-slug")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    fork_api = get_fork_api()
    uuid_str = "5263003e-54ee-48c9-897b-91bb9518d3bf"
    segments = fork_api.project(uuid_str)
    assert segments == ("workspaces", "my-slug", "projects", uuid_str)

    # Invalid UUID should raise ValueError
    with pytest.raises(ValueError, match="UUID"):
        fork_api.project("not-a-valid-uuid")


def test_timeout_raises_without_retry(monkeypatch):
    """Mutating write timeout must not be retried."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "my-slug")
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)

    import requests

    call_count = 0

    def mock_send(self, request, **kwargs):
        nonlocal call_count
        call_count += 1
        raise requests.Timeout("Connection timed out")

    monkeypatch.setattr(requests.Session, "send", mock_send)

    fork_api = get_fork_api()
    with pytest.raises(ForkAPIError, match="timed out"):
        fork_api.request("POST", ("workspaces", "my-slug", "projects"), body={"name": "New"})

    assert call_count == 1, "Write operation must not be retried on timeout"


def test_fork_v1_header_mcp_advertises_all_seven_tools(monkeypatch):
    """Header-http FastMCP server also advertises all 7 tools under fork-v1."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    from plane_mcp.server import get_header_mcp

    server = get_header_mcp()
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == {
        "state",
        "workitem",
        "member",
        "workitem_relation",
        "project",
        "intake",
        "asset",
    }


def test_fork_v1_instructions(monkeypatch):
    """get_server_instructions() returns fork v1 instructions under fork-v1 profile."""
    from plane_mcp.instructions import FORK_V1_SERVER_INSTRUCTIONS, SERVER_INSTRUCTIONS, get_server_instructions

    monkeypatch.setenv("PLANE_API_PROFILE", "default")
    assert get_server_instructions() == SERVER_INSTRUCTIONS

    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    assert get_server_instructions() == FORK_V1_SERVER_INSTRUCTIONS
