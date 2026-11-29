"""Project files and user profile images that are not bound to a work item.

A generic (project) asset belongs to its project even without a work item; this
fork exposes no generic delete and no listing at all. User avatars and covers
can be uploaded and deleted.

An upload is a strict three-step dance: register the file with Plane, POST the
bytes directly to object storage, then confirm the upload back on Plane. The
bytes go only to an origin the operator listed in PLANE_ASSET_STORAGE_ORIGINS;
the presigned URL and its signing fields are used internally and never returned
or logged. Each step runs once -- a failure names its phase and stops.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any, Literal
from urllib.parse import urlsplit

import requests
from fastmcp import FastMCP

from plane_mcp.attachments import UPLOAD_SIZE_LIMIT
from plane_mcp.fork_v1.transport import ForkAPI, ForkAPIError, get_fork_api
from plane_mcp.toolkit import Action, build_annotations, build_description, needs, one_of

NAME = "asset"
TITLE = "Files"

USER_ENTITY_TYPES = ("USER_AVATAR", "USER_COVER")
USER_MIME_TYPES = ("image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif")

# Base64 is four characters per three decoded bytes; the length is checked
# before decoding so an oversized paste never allocates or travels.
MAX_ENCODED_LENGTH = ((UPLOAD_SIZE_LIMIT + 2) // 3) * 4

STORAGE_ORIGINS_ENV = "PLANE_ASSET_STORAGE_ORIGINS"
STORAGE_TIMEOUT = 30

ACTIONS = (
    Action(
        "upload_project",
        ("project_id", "name", "mime_type", "content_base64"),
        ("external_source", "external_id"),
        note="a project file not bound to a work item; external_source and external_id travel as a pair",
    ),
    Action("download_url", ("asset_id",), read=True, note="temporary signed link for a project file"),
    Action(
        "upload_user",
        ("entity_type", "name", "mime_type", "content_base64"),
        note="USER_AVATAR or USER_COVER, raster images only",
    ),
    Action("delete_user", ("asset_id",), destructive=True, note="user images only; project files have no delete"),
)

FOOTER = (
    "content_base64 is the file itself, base64-encoded: there is no way to read a file from this "
    f"server's disk. The decoded file must not exceed {UPLOAD_SIZE_LIMIT} bytes. "
    f"entity_type is one of: {', '.join(USER_ENTITY_TYPES)}; user images allow only "
    f"{', '.join(USER_MIME_TYPES)}. "
    "A project file belongs to its project even when it is attached to no work item. "
    "This fork has no generic file listing and no delete for project files. "
    "Uploads reach object storage only at an origin the operator configured in "
    f"{STORAGE_ORIGINS_ENV}; when an upload or its confirmation fails, the failure names its phase "
    "and the file is never created again silently."
)

LEGACY = {}


def _decode_payload(content_base64: str) -> tuple[bytes | None, str | None]:
    """Strictly decode the upload: length before decoding, size and emptiness after."""
    if not content_base64:
        return None, "Error: content_base64 is required."
    compact = "".join(content_base64.split())
    if len(compact) > MAX_ENCODED_LENGTH:
        return None, (
            f"Error: content_base64 is too long: more than {UPLOAD_SIZE_LIMIT} bytes once decoded. "
            "Nothing was uploaded."
        )
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None, "Error: content_base64 is not valid base64. Nothing was uploaded."
    if not data:
        return None, "Error: content_base64 decodes to an empty file. Nothing was uploaded."
    if len(data) > UPLOAD_SIZE_LIMIT:
        return None, f"Error: the decoded file is {len(data)} bytes, over the {UPLOAD_SIZE_LIMIT} byte limit."
    return data, None


def _origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of a URL, or None when it is not a plain http(s) origin."""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return (scheme, parts.hostname.lower(), port or (443 if scheme == "https" else 80))


def _configured_origins() -> set[tuple[str, str, int]]:
    """The operator's storage allow-list from PLANE_ASSET_STORAGE_ORIGINS.

    An entry written without a scheme means https. http is honoured only when
    spelled out in full -- an explicitly configured local storage stand.
    """
    allowed: set[tuple[str, str, int]] = set()
    for entry in os.getenv(STORAGE_ORIGINS_ENV, "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        origin = _origin_of(entry if "://" in entry else f"https://{entry}")
        if origin is not None:
            allowed.add(origin)
    return allowed


def _post_to_storage(url: str, fields: dict[str, Any], name: str, data: bytes, mime_type: str) -> str | None:
    """One multipart POST with no auth, cookies or redirects. None on success."""
    with requests.Session() as session:
        try:
            response = session.post(
                url,
                data=fields,
                files={"file": (name, data, mime_type)},
                timeout=STORAGE_TIMEOUT,
                allow_redirects=False,
            )
        except requests.Timeout:
            return "the storage upload timed out and was not retried"
        except requests.RequestException as exc:
            return f"the storage upload failed ({type(exc).__name__})"
    if 300 <= response.status_code < 400:
        return (
            f"the storage answered with a redirect (HTTP {response.status_code}) which was not followed, "
            "so the signing key was not sent to another origin"
        )
    if response.status_code >= 400:
        return f"the storage rejected the upload (HTTP {response.status_code})"
    return None


def _register_failure(exc: ForkAPIError) -> str:
    """Turn a rejected registration into a message; 409 is a conflict, not a success."""
    if exc.status_code == 409:
        existing = "unknown"
        try:
            existing = str((json.loads(exc.response_body or "") or {}).get("asset_id") or existing)
        except (ValueError, TypeError):
            pass
        return (
            f"Error: asset upload conflict: the server already holds asset_id {existing} for this "
            "external_source/external_id pair. Nothing was uploaded."
        )
    return f"Error: asset upload failed at phase 'register': {exc}"


def _run_upload(
    api: ForkAPI,
    *,
    create_segments: tuple[str, ...],
    create_body: dict[str, Any],
    confirm_prefix: tuple[str, ...],
    name: str,
    mime_type: str,
    data: bytes,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | str:
    """Register, upload to the configured storage origin, confirm. One shot per phase."""
    try:
        registered = api.request("POST", create_segments, body=create_body)
    except ForkAPIError as exc:
        return _register_failure(exc)
    if not isinstance(registered, dict):
        return "Error: asset upload failed at phase 'register': the server returned no asset record."

    asset_id = str(registered.get("asset_id") or "")
    upload_data = registered.get("upload_data") or {}
    upload_url = str(upload_data.get("url") or "")
    fields = upload_data.get("fields") or {}
    if not asset_id or not upload_url:
        return "Error: asset upload failed at phase 'register': the server returned no upload target."

    origin = _origin_of(upload_url)
    if origin is None or origin not in _configured_origins():
        return (
            "Error: asset upload refused: the storage origin of the presigned URL is not among the "
            f"origins configured in {STORAGE_ORIGINS_ENV}. Nothing was uploaded and no key was sent."
        )

    if failure := _post_to_storage(upload_url, fields, name, data, mime_type):
        return f"Error: asset upload failed at phase 'storage upload' for asset_id {asset_id}: {failure}."

    try:
        api.request("PATCH", confirm_prefix + (asset_id,), body={})
    except ForkAPIError as exc:
        return (
            f"Error: asset upload failed at phase 'confirm' for asset_id {asset_id}: {exc}. "
            "The bytes are in storage but the upload is unconfirmed; the file was not created again."
        )

    return {
        "asset_id": asset_id,
        "asset_name": name,
        "asset_type": mime_type,
        "size": len(data),
        **(extra or {}),
    }


def register(mcp: FastMCP) -> None:
    # No return annotation, deliberately: a union return makes FastMCP wrap every
    # structured result in {"result": ...}, and a dict-only annotation crashes on
    # the Error: strings that validation returns. The catalogue strips output
    # schemas from advertising anyway, so nothing is lost on the wire.
    @mcp.tool(
        name=NAME,
        description=build_description("Project files and user profile images.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def asset(
        action: Literal["upload_project", "download_url", "upload_user", "delete_user"],
        project_id: str = "",
        asset_id: str = "",
        name: str = "",
        mime_type: str = "",
        content_base64: str = "",
        external_source: str = "",
        external_id: str = "",
        entity_type: str = "",
    ):
        api = get_fork_api()

        if action == "upload_project":
            if error := needs(
                action, project_id=project_id, name=name, mime_type=mime_type, content_base64=content_base64
            ):
                return error
            if bool(external_source) != bool(external_id):
                return "Error: external_source and external_id must be supplied together."
            data, failure = _decode_payload(content_base64)
            if failure:
                return failure
            try:
                project_uuid = api.project(project_id)[-1]
            except ValueError as exc:
                return f"Error: {exc}"
            create_body: dict[str, Any] = {
                "project_id": project_uuid,
                "name": name,
                "type": mime_type,
                "size": len(data),
            }
            if external_source:
                create_body["external_source"] = external_source
                create_body["external_id"] = external_id
            # Generic assets live at the workspace root; project_id is a body field.
            workspace_root = ("workspaces", api.workspace_slug, "assets")
            return _run_upload(
                api,
                create_segments=workspace_root,
                create_body=create_body,
                confirm_prefix=workspace_root,
                name=name,
                mime_type=mime_type,
                data=data,
            )

        if action == "download_url":
            if error := needs(action, asset_id=asset_id):
                return error
            try:
                record = api.request("GET", ("workspaces", api.workspace_slug, "assets", asset_id))
            except (ForkAPIError, ValueError) as exc:
                return f"Error: {exc}"
            if not isinstance(record, dict):
                return f"Error: asset {asset_id} was not returned by the server."
            return {key: record.get(key) for key in ("asset_url", "asset_id", "asset_name", "asset_type")}

        if action == "upload_user":
            if error := needs(
                action, entity_type=entity_type, name=name, mime_type=mime_type, content_base64=content_base64
            ):
                return error
            if error := one_of("entity_type", entity_type, USER_ENTITY_TYPES):
                return error
            if error := one_of("mime_type", mime_type, USER_MIME_TYPES):
                return error
            data, failure = _decode_payload(content_base64)
            if failure:
                return failure
            return _run_upload(
                api,
                create_segments=("assets", "user-assets"),
                create_body={"entity_type": entity_type, "name": name, "type": mime_type, "size": len(data)},
                confirm_prefix=("assets", "user-assets"),
                name=name,
                mime_type=mime_type,
                data=data,
                extra={"entity_type": entity_type},
            )

        # action == "delete_user"
        if error := needs(action, asset_id=asset_id):
            return error
        try:
            api.request("DELETE", ("assets", "user-assets", asset_id))
        except (ForkAPIError, ValueError) as exc:
            return f"Error: {exc}"
        return {"deleted": True, "asset_id": asset_id}
