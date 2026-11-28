"""Contract tests for the fork v1 asset resource (Task 7).

Uploads run a strict three-step dance: register on Plane, POST the bytes to the
operator-configured storage origin only, then confirm on Plane. A failure at any
step must stop the dance before the confirm PATCH, never send the signing key to
another origin, and never report a half-done upload as success.
"""

from __future__ import annotations

import base64
import json
import re

import pytest
from fastmcp.exceptions import ToolError

from plane_mcp.attachments import UPLOAD_SIZE_LIMIT

PROJECT_ID = "11111111-2222-4333-8444-555555555555"
ASSET_ID = "9999aaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
EXISTING_ID = "7777aaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
WORKSPACE = "test-workspace"
GENERIC_PATH = f"/api/v1/workspaces/{WORKSPACE}/assets/"
USER_PATH = "/api/v1/assets/user-assets/"
PAYLOAD = b"\x89PNG\r\n\x1a\n some png bytes"
B64 = base64.b64encode(PAYLOAD).decode()
UPLOAD_FIELDS = {"key": "ws/asset-key", "policy": "base64policy", "x-amz-signature": "sig123"}
MAX_ENCODED_LENGTH = ((UPLOAD_SIZE_LIMIT + 2) // 3) * 4


def confirm_count(api) -> int:
    """Upload confirmations are PATCHes; none may follow a failed upload."""
    return sum(1 for request in api.requests if request.method == "PATCH")


def classify(request) -> str:
    """Where a recorded request went: the Plane API or the object storage."""
    destination = "Plane" if request.path.startswith("/api/v1/") else "storage"
    return f"{request.method} {destination}"


def register_response(url: str, *, asset_id: str = ASSET_ID, fields: dict | None = None) -> dict:
    return {
        "upload_data": {"url": url, "fields": fields or dict(UPLOAD_FIELDS)},
        "asset_id": asset_id,
        "asset_url": f"https://plane.invalid/assets/{asset_id}",
    }


def upload_project(call, **overrides):
    """upload_project with the test file's defaults; overrides replace any argument."""
    args = {"project_id": PROJECT_ID, "name": "diagram.png", "mime_type": "image/png", "content_base64": B64}
    args.update(overrides)
    return call("asset", "upload_project", **args)


def parse_multipart(body: bytes, content_type: str) -> tuple[dict, dict]:
    """Split a multipart/form-data body into (form fields, file part)."""
    boundary = content_type.split("boundary=")[1].strip().strip('"').encode()
    fields: dict = {}
    file_part: dict = {}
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


def test_upload_project_full_cycle(api, call, monkeypatch):
    """POST Plane, POST storage, PATCH Plane; the key never leaves the configured origin."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "http://minio.internal:9000")
    api.respond("POST", GENERIC_PATH, data=register_response("http://minio.internal:9000/uploads?x-id=PutObject"))
    api.respond("POST", "/uploads", data=None, status_code=204)
    api.respond("PATCH", f"/assets/{ASSET_ID}/", data=None, status_code=204)

    result = call(
        "asset",
        "upload_project",
        project_id=PROJECT_ID,
        name="diagram.png",
        mime_type="image/png",
        content_base64=B64,
    )

    assert [classify(request) for request in api.requests] == ["POST Plane", "POST storage", "PATCH Plane"]

    register, storage, confirm = api.requests
    assert register.body == {"project_id": PROJECT_ID, "name": "diagram.png", "type": "image/png", "size": len(PAYLOAD)}

    assert "X-Api-Key" not in storage.headers
    assert not any(key.lower() in ("x-api-key", "authorization", "cookie") for key in storage.headers)
    form_fields, file_part = parse_multipart(storage.data, storage.headers["Content-Type"])
    assert form_fields == UPLOAD_FIELDS
    assert file_part["name"] == "file"
    assert file_part["filename"] == "diagram.png"
    assert file_part["mime"] == "image/png"
    assert file_part["bytes"] == PAYLOAD

    assert confirm.body == {}
    assert confirm.path.endswith(f"/assets/{ASSET_ID}/")

    expected = {"asset_id": ASSET_ID, "asset_name": "diagram.png", "asset_type": "image/png", "size": len(PAYLOAD)}
    assert result == expected
    assert "policy" not in json.dumps(result)


def test_upload_project_with_external_pair(api, call, monkeypatch):
    """external_source and external_id travel together into the register body."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond("POST", "/uploads", data=None, status_code=204)
    api.respond("PATCH", f"/assets/{ASSET_ID}/", data=None, status_code=204)

    call(
        "asset",
        "upload_project",
        project_id=PROJECT_ID,
        name="diagram.png",
        mime_type="image/png",
        content_base64=B64,
        external_source="github",
        external_id="ext-1",
    )

    assert api.requests[0].body == {
        "project_id": PROJECT_ID,
        "name": "diagram.png",
        "type": "image/png",
        "size": len(PAYLOAD),
        "external_source": "github",
        "external_id": "ext-1",
    }


def test_external_pair_must_be_complete(api, call):
    """Half a pair is refused before anything is sent."""
    with pytest.raises(ToolError) as exc:
        call(
            "asset",
            "upload_project",
            project_id=PROJECT_ID,
            name="diagram.png",
            mime_type="image/png",
            content_base64=B64,
            external_source="github",
        )

    assert "external_source and external_id" in str(exc.value)
    assert api.requests == []


def test_storage_403_stops_before_confirm(api, call, monkeypatch):
    """A rejected upload is not confirmed."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond("POST", "/uploads", data="<Error><Code>AccessDenied</Code></Error>", status_code=403)

    with pytest.raises(ToolError) as exc:
        upload_project(call)

    assert "403" in str(exc.value)
    assert confirm_count(api) == 0


def test_storage_redirect_is_not_followed(api, call, monkeypatch):
    """A redirect must not carry the signing key to another origin."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond(
        "POST", "/uploads", data=None, status_code=307, headers={"Location": "https://evil.example.com/uploads"}
    )

    with pytest.raises(ToolError) as exc:
        upload_project(call)

    assert "redirect" in str(exc.value)
    assert confirm_count(api) == 0
    assert len(api.requests) == 2


def test_untrusted_storage_origin_is_refused(api, call, monkeypatch):
    """When the presigned URL changes origin, nothing is sent to it."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "http://minio.internal:9000")
    api.respond("POST", GENERIC_PATH, data=register_response("http://evil.example.com/uploads"))

    with pytest.raises(ToolError) as exc:
        upload_project(call)

    assert "PLANE_ASSET_STORAGE_ORIGINS" in str(exc.value)
    assert confirm_count(api) == 0
    assert len(api.requests) == 1


def test_http_origin_needs_explicit_configuration(api, call, monkeypatch):
    """A bare configured host means https; http needs the operator to spell it out."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("http://storage.example.com/uploads"))

    with pytest.raises(ToolError) as exc:
        upload_project(call)

    assert "PLANE_ASSET_STORAGE_ORIGINS" in str(exc.value)
    assert confirm_count(api) == 0
    assert len(api.requests) == 1


def test_bare_configured_host_defaults_to_https(api, call, monkeypatch):
    """A bare configured host accepts its https origin."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond("POST", "/uploads", data=None, status_code=204)
    api.respond("PATCH", f"/assets/{ASSET_ID}/", data=None, status_code=204)

    result = upload_project(call)

    assert [classify(request) for request in api.requests] == ["POST Plane", "POST storage", "PATCH Plane"]
    assert result["asset_id"] == ASSET_ID


def test_dedup_conflict_reports_the_server_id(api, call, monkeypatch):
    """409 is a conflict carrying the server's id, not a successful upload."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond(
        "POST",
        GENERIC_PATH,
        data={
            "message": "Asset with same external id and source already exists",
            "asset_id": EXISTING_ID,
            "asset_url": f"https://plane.invalid/assets/{EXISTING_ID}",
        },
        status_code=409,
    )

    with pytest.raises(ToolError) as exc:
        call(
            "asset",
            "upload_project",
            project_id=PROJECT_ID,
            name="diagram.png",
            mime_type="image/png",
            content_base64=B64,
            external_source="github",
            external_id="ext-1",
        )

    assert EXISTING_ID in str(exc.value)
    assert confirm_count(api) == 0
    assert len(api.requests) == 1


def test_oversized_payload_is_refused_before_decode(api, call):
    """The base64 length is checked before anything is decoded or sent."""
    with pytest.raises(ToolError) as exc:
        call(
            "asset",
            "upload_project",
            project_id=PROJECT_ID,
            name="big.bin",
            mime_type="application/octet-stream",
            content_base64="A" * (MAX_ENCODED_LENGTH + 4),
        )

    assert str(UPLOAD_SIZE_LIMIT) in str(exc.value)
    assert api.requests == []


def test_invalid_base64_is_refused(api, call):
    """Undecodable content stops the upload before any request."""
    with pytest.raises(ToolError) as exc:
        call(
            "asset",
            "upload_project",
            project_id=PROJECT_ID,
            name="diagram.png",
            mime_type="image/png",
            content_base64="definitely not base64!!",
        )

    assert "base64" in str(exc.value)
    assert api.requests == []


def test_confirm_failure_names_the_asset_and_phase(api, call, monkeypatch):
    """A failed confirm reports asset_id and phase; the file is not created again."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond("POST", GENERIC_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond("POST", "/uploads", data=None, status_code=204)
    api.respond("PATCH", f"/assets/{ASSET_ID}/", data={"detail": "boom"}, status_code=500)

    with pytest.raises(ToolError) as exc:
        upload_project(call)

    message = str(exc.value)
    assert ASSET_ID in message
    assert "confirm" in message
    register_posts = [r for r in api.requests if r.method == "POST" and r.path.startswith("/api/v1/")]
    assert len(register_posts) == 1


def test_download_url_returns_the_temporary_link(api, call):
    """The generic GET hands the client the signed URL and metadata."""
    record = {
        "asset_id": ASSET_ID,
        "asset_url": "https://signed.example/obj?X-Amz-Signature=abc",
        "asset_name": "diagram.png",
        "asset_type": "image/png",
    }
    api.respond("GET", f"/assets/{ASSET_ID}/", data=record)

    result = call("asset", "download_url", asset_id=ASSET_ID)

    assert result == record
    assert api.requests[0].path.endswith(f"/assets/{ASSET_ID}/")


@pytest.mark.parametrize("entity_type", ["USER_AVATAR", "USER_COVER"])
def test_upload_user_full_cycle(api, call, monkeypatch, entity_type):
    """Both user entity types follow the same three-step dance on the user routes."""
    monkeypatch.setenv("PLANE_ASSET_STORAGE_ORIGINS", "https://storage.example.com")
    api.respond("POST", USER_PATH, data=register_response("https://storage.example.com/uploads"))
    api.respond("POST", "/uploads", data=None, status_code=204)
    api.respond("PATCH", f"/assets/user-assets/{ASSET_ID}/", data=None, status_code=204)

    result = call(
        "asset", "upload_user", entity_type=entity_type, name="me.png", mime_type="image/png", content_base64=B64
    )

    expected_body = {"entity_type": entity_type, "name": "me.png", "type": "image/png", "size": len(PAYLOAD)}
    assert api.requests[0].body == expected_body
    assert api.requests[2].path == f"/api/v1/assets/user-assets/{ASSET_ID}/"
    assert api.requests[2].body == {}
    assert result == {
        "asset_id": ASSET_ID,
        "asset_name": "me.png",
        "asset_type": "image/png",
        "size": len(PAYLOAD),
        "entity_type": entity_type,
    }


@pytest.mark.parametrize("mime_type", ["text/plain", "application/pdf", "image/svg+xml"])
def test_upload_user_rejects_non_image_mime(api, call, mime_type):
    """User images are limited to the allow-listed raster formats."""
    with pytest.raises(ToolError) as exc:
        call("asset", "upload_user", entity_type="USER_AVATAR", name="doc", mime_type=mime_type, content_base64=B64)

    assert "mime_type" in str(exc.value)
    assert api.requests == []


def test_upload_user_rejects_unknown_entity_type(api, call):
    """Only USER_AVATAR and USER_COVER exist."""
    with pytest.raises(ToolError) as exc:
        call(
            "asset",
            "upload_user",
            entity_type="USER_BANNER",
            name="me.png",
            mime_type="image/png",
            content_base64=B64,
        )

    assert "entity_type" in str(exc.value)
    assert api.requests == []


def test_delete_user_asset(api, call):
    """User images can be removed again through the user detail route."""
    api.respond("DELETE", f"/assets/user-assets/{ASSET_ID}/", data=None, status_code=204)

    result = call("asset", "delete_user", asset_id=ASSET_ID)

    assert api.requests[0].method == "DELETE"
    assert api.requests[0].path == f"/api/v1/assets/user-assets/{ASSET_ID}/"
    assert result == {"deleted": True, "asset_id": ASSET_ID}


def test_no_generic_delete_or_list_actions():
    """This fork exposes no generic asset delete and no listing at all."""
    from plane_mcp.fork_v1 import asset as asset_module
    from plane_mcp.toolkit import action_names

    assert set(action_names(asset_module.ACTIONS)) == {"upload_project", "download_url", "upload_user", "delete_user"}
