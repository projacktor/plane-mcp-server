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


FORK_TOOL_NAMES = {
    "state",
    "workitem",
    "member",
    "workitem_relation",
    "project",
    "intake",
    "asset",
}


def _advertised_names(server) -> set[str]:
    return {t.name for t in asyncio.run(server.list_tools())}


def test_absent_profile_is_fork_v1_with_seven_tools(monkeypatch):
    """With PLANE_API_PROFILE unset, the fork-v1 catalogue is the default.

    This is the user-visible correction: a self-hosted fork installation needs
    no PLANE_API_PROFILE variable at all.
    """
    monkeypatch.delenv("PLANE_API_PROFILE", raising=False)
    assert get_api_profile() == "fork-v1"

    names = _advertised_names(get_stdio_mcp())
    assert names == FORK_TOOL_NAMES

    # Validation middleware accepts exactly the advertised tools.
    assert set(ValidateActionArguments()._accepted.keys()) == names


def test_blank_profile_is_fork_v1(monkeypatch):
    """A blank or whitespace-only variable is treated as absent."""
    for blank in ("", "   ", "\t"):
        monkeypatch.setenv("PLANE_API_PROFILE", blank)
        assert get_api_profile() == "fork-v1"


def test_explicit_fork_v1_is_an_accepted_alias(monkeypatch):
    """PLANE_API_PROFILE=fork-v1 is still accepted, as a spelling of the default."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    assert get_api_profile() == "fork-v1"
    assert _advertised_names(get_stdio_mcp()) == FORK_TOOL_NAMES


def test_cloud_profile_is_an_explicit_opt_in(monkeypatch):
    """PLANE_API_PROFILE=cloud selects the original 33-tool catalogue."""
    monkeypatch.setenv("PLANE_API_PROFILE", "cloud")
    assert get_api_profile() == "cloud"
    server_cloud = get_stdio_mcp()

    cloud_names = _advertised_names(server_cloud)
    assert cloud_names == {mod.NAME for mod in RESOURCES}

    # Validation action names match advertised action names for the cloud server.
    assert set(ValidateActionArguments()._accepted.keys()) == cloud_names


def test_default_alias_keeps_the_cloud_catalogue(monkeypatch):
    """PLANE_API_PROFILE=default is a deprecated alias for 'cloud'.

    Backward compatibility: before the fork-v1 default, 'default' named the
    cloud catalogue, so an existing deployment that pins it keeps its behaviour.
    """
    monkeypatch.setenv("PLANE_API_PROFILE", "default")
    assert get_api_profile() == "cloud"
    assert _advertised_names(get_stdio_mcp()) == {mod.NAME for mod in RESOURCES}


def test_both_catalogues_register_sequentially(monkeypatch):
    """Register the fork default and the cloud opt-in sequentially on one process."""
    monkeypatch.delenv("PLANE_API_PROFILE", raising=False)
    assert _advertised_names(get_stdio_mcp()) == FORK_TOOL_NAMES

    monkeypatch.setenv("PLANE_API_PROFILE", "cloud")
    assert _advertised_names(get_stdio_mcp()) == {mod.NAME for mod in RESOURCES}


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
    """Unknown profile value raises startup error naming the accepted values."""
    monkeypatch.setenv("PLANE_API_PROFILE", "unknown-profile")
    with pytest.raises(ValueError, match="PLANE_API_PROFILE") as exc_info:
        get_api_profile()
    message = str(exc_info.value)
    assert "cloud" in message and "fork-v1" in message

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


def test_default_header_mcp_advertises_all_seven_tools(monkeypatch):
    """Header-http FastMCP server advertises the 7 fork tools with no profile set."""
    monkeypatch.delenv("PLANE_API_PROFILE", raising=False)
    from plane_mcp.server import get_header_mcp

    server = get_header_mcp()
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == FORK_TOOL_NAMES


def test_fork_v1_instructions(monkeypatch):
    """get_server_instructions() follows the profile: fork by default, cloud on opt-in."""
    from plane_mcp.instructions import FORK_V1_SERVER_INSTRUCTIONS, SERVER_INSTRUCTIONS, get_server_instructions

    monkeypatch.delenv("PLANE_API_PROFILE", raising=False)
    assert get_server_instructions() == FORK_V1_SERVER_INSTRUCTIONS

    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    assert get_server_instructions() == FORK_V1_SERVER_INSTRUCTIONS

    monkeypatch.setenv("PLANE_API_PROFILE", "cloud")
    assert get_server_instructions() == SERVER_INSTRUCTIONS

    monkeypatch.setenv("PLANE_API_PROFILE", "default")
    assert get_server_instructions() == SERVER_INSTRUCTIONS
