"""Plane client initialization for MCP server."""

import os
from typing import Any, NamedTuple

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.logging import get_logger
from plane import PlaneClient

logger = get_logger(__name__)

SUPPORTED_PROFILES = ("default", "fork-v1")


def get_api_profile() -> str:
    """Return the active API profile, defaulting to 'default'.

    Raises:
        ValueError: If PLANE_API_PROFILE is not one of the supported profiles.
    """
    profile = os.getenv("PLANE_API_PROFILE", "default").strip()
    if not profile:
        profile = "default"
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(f"Invalid PLANE_API_PROFILE: {profile!r}. Expected one of {SUPPORTED_PROFILES}.")
    return profile


class PlaneClientContext(NamedTuple):
    """Context containing Plane client and workspace information."""

    client: PlaneClient
    workspace_slug: str


class ResolvedCredentials(NamedTuple):
    """Unified resolved connection credentials."""

    base_url: str
    api_key: str
    workspace_slug: str
    auth_method: str
    access_token: str | None = None


def _workspace_slug(token: AccessToken | None) -> str:
    """The slug a connection is bound to: its token's claim, else the environment."""
    if token:
        return token.claims.get("workspace_slug", "")
    return os.getenv("PLANE_WORKSPACE_SLUG", "")


def _connected_via(token: AccessToken | None) -> str:
    """How a connection authenticated: its token's claim, else the environment."""
    if token:
        return token.claims.get("auth_method", "oauth")
    return "environment"


def current_workspace() -> dict[str, Any]:
    """The workspace this connection is bound to, as far as its credentials say."""
    token = get_access_token()
    detail = (token.claims.get("workspace") if token else None) or {}
    return {
        "slug": _workspace_slug(token),
        "id": detail.get("id"),
        "name": detail.get("name"),
        "connected_via": _connected_via(token),
    }


def resolve_credentials(*, allow_oauth: bool = True) -> ResolvedCredentials:
    """Resolve base URL and credentials for the current connection context.

    Unified resolver: does not fall back to environment API key if an access token is present.
    """
    base_url = (os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so")).rstrip("/")
    stored_access_token: AccessToken | None = get_access_token()

    if stored_access_token:
        auth_method = _connected_via(stored_access_token)
        workspace_slug = _workspace_slug(stored_access_token)
        token = stored_access_token.token

        if auth_method in ("api_key_env", "api_key_header"):
            api_key = token
            access_token = None
        else:
            if not allow_oauth:
                raise ValueError("OAuth authentication is not supported in fork-v1 profile")
            api_key = ""
            access_token = token

        return ResolvedCredentials(
            base_url=base_url,
            api_key=api_key,
            workspace_slug=workspace_slug,
            auth_method=auth_method,
            access_token=access_token,
        )

    # stdio / environment credentials
    api_key = os.getenv("PLANE_API_KEY", "")
    workspace_slug = os.getenv("PLANE_WORKSPACE_SLUG", "")
    return ResolvedCredentials(
        base_url=base_url,
        api_key=api_key,
        workspace_slug=workspace_slug,
        auth_method="environment",
        access_token=None,
    )


def get_plane_client_context() -> PlaneClientContext:
    """Initialize and return a PlaneClient instance with workspace context."""
    creds = resolve_credentials(allow_oauth=True)

    if creds.access_token:
        client = PlaneClient(
            base_url=creds.base_url,
            access_token=creds.access_token,
        )
    else:
        client = PlaneClient(
            base_url=creds.base_url,
            api_key=creds.api_key,
        )

    return PlaneClientContext(
        client=client,
        workspace_slug=creds.workspace_slug,
    )
