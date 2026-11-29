"""HTTP transport and client for Plane Fork v1 public Django REST API."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import requests

logger = logging.getLogger(__name__)


class ForkAPIError(Exception):
    """Exception raised when a Fork API HTTP request fails."""

    def __init__(self, message: str, status_code: int | None = None, response_body: Any = None) -> None:
        self.status_code = status_code
        self.response_body = response_body
        prefix = f"HTTP {status_code}: " if status_code else ""
        super().__init__(f"{prefix}{message}")


def _clean_drf_error(response: requests.Response) -> str:
    """Extract a cleaned error message from a Django REST Framework error response."""
    try:
        data = response.json()
    except Exception:
        text = response.text.strip()
        return text if text else response.reason or "Unknown error"

    if isinstance(data, dict):
        if "detail" in data:
            return str(data["detail"])
        if "error" in data:
            err = data["error"]
            if isinstance(err, str):
                return err
            if isinstance(err, dict) and "message" in err:
                return str(err["message"])
            return str(err)
        parts = []
        for field, errors in data.items():
            if isinstance(errors, list):
                parts.append(f"{field}: {', '.join(str(e) for e in errors)}")
            elif isinstance(errors, dict):
                sub_parts = [f"{k}: {v}" for k, v in errors.items()]
                parts.append(f"{field}: {'; '.join(sub_parts)}")
            else:
                parts.append(f"{field}: {errors}")
        return "; ".join(parts) if parts else str(data)
    if isinstance(data, list):
        return ", ".join(str(item) for item in data)
    return str(data)


class ForkAPI:
    """Direct HTTP client for the Plane Fork v1 REST API.

    Guarantees:
    - Base URL relative to /api/v1/
    - Per-call isolated Session with timeout=30s and allow_redirects=False
    - No secret leakage in logging
    - Validates path segments and refuses full URLs or slashes
    - No write retries on timeout
    - Trailing slash on all endpoints
    """

    def __init__(self, base_url: str, api_key: str, workspace_slug: str) -> None:
        if not workspace_slug or "/" in workspace_slug or "\\" in workspace_slug:
            raise ValueError(f"Invalid workspace_slug: {workspace_slug!r}")
        if not api_key:
            raise ValueError("api_key must be non-empty")

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.workspace_slug = workspace_slug

    def project(self, project_id: str) -> tuple[str, ...]:
        """Build path segments for a project root: ('workspaces', slug, 'projects', uuid)."""
        try:
            uuid_obj = uuid.UUID(str(project_id))
        except (ValueError, AttributeError, TypeError) as err:
            raise ValueError(f"Invalid project_id UUID: {project_id!r}") from err

        return ("workspaces", self.workspace_slug, "projects", str(uuid_obj))

    def request(
        self,
        method: str,
        segments: tuple[str, ...],
        *,
        params: dict | None = None,
        body: dict | None = None,
    ) -> dict | list | None:
        """Execute an authenticated HTTP request to the Plane fork API.

        Args:
            method: HTTP method ('GET', 'POST', 'PATCH', 'DELETE', etc.)
            segments: Path components relative to /api/v1/ (e.g. ('workspaces', slug, 'projects'))
            params: Optional query parameters
            body: Optional request JSON body

        Returns:
            Decoded JSON response dict or list, or None for empty 204 response.

        Raises:
            ValueError: If segments are invalid.
            ForkAPIError: On HTTP error, redirect, or timeout.
        """
        if not segments or not isinstance(segments, tuple):
            raise ValueError("Segments must be a non-empty tuple of strings")

        for seg in segments:
            if not isinstance(seg, str) or not seg:
                raise ValueError(f"Invalid path segment: {seg!r}. Segments cannot be empty.")
            if "/" in seg or "\\" in seg or seg.startswith("http://") or seg.startswith("https://"):
                raise ValueError(f"Invalid path segment: {seg!r}. Segments cannot contain slashes or URLs.")

        endpoint_path = "/".join(segments)
        url = f"{self.base_url}/api/v1/{endpoint_path}/"

        headers = {
            "X-Api-Key": self.api_key,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        # Log request without secret tokens or body payloads
        logger.debug("Plane Fork API %s %s", method.upper(), endpoint_path)

        with requests.Session() as session:
            try:
                response = session.request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    json=body if body is not None else None,
                    headers=headers,
                    timeout=30,
                    allow_redirects=False,
                )
            except requests.Timeout as err:
                logger.error("Plane Fork API request timed out: %s %s", method.upper(), endpoint_path)
                raise ForkAPIError(f"Request timed out after 30 seconds: {err}", status_code=504) from err
            except requests.RequestException as err:
                logger.error("Plane Fork API request failed: %s %s: %s", method.upper(), endpoint_path, err)
                raise ForkAPIError(f"Request failed: {err}") from err

        if 300 <= response.status_code < 400:
            location = response.headers.get("Location", "")
            raise ForkAPIError(
                f"Unexpected redirect (HTTP {response.status_code}) to {location}",
                status_code=response.status_code,
            )

        if response.status_code >= 400:
            message = _clean_drf_error(response)
            raise ForkAPIError(
                message,
                status_code=response.status_code,
                response_body=response.text,
            )

        if response.status_code == 204 or not response.content.strip():
            return None

        try:
            return response.json()
        except Exception as err:
            raise ForkAPIError(
                f"Failed to decode JSON response: {err}",
                status_code=response.status_code,
                response_body=response.text,
            ) from err


def get_fork_api() -> ForkAPI:
    """Return ForkAPI configured with credentials from the active connection."""
    from plane_mcp.client import resolve_credentials

    creds = resolve_credentials(allow_oauth=False)
    if not creds.api_key:
        raise ValueError("Plane API key is required for fork-v1 profile")
    if not creds.workspace_slug:
        raise ValueError("Plane workspace slug is required for fork-v1 profile")

    return ForkAPI(
        base_url=creds.base_url,
        api_key=creds.api_key,
        workspace_slug=creds.workspace_slug,
    )
