"""Shared fixtures for fork_v1 test suite.

Provides:
- api: records all HTTP calls made by ForkAPI transport and provides Django-like responses.
- call: fixture calling FastMCP call_tool synchronously, returning decoded output or raising on tool error.
- packaged: the built wheel installed into a clean venv outside the source tree (session scope).
- mock_plane: a controlled mock of the fork REST API and its storage on a real loopback socket.
- wire: a real MCP client session over child stdio of the packaged entry point.
"""

from __future__ import annotations

import asyncio
import io
import json
import urllib.parse
from collections.abc import Callable
from typing import Any

import pytest
import requests
from fastmcp.exceptions import ToolError

from tests.fork_v1.mock_plane import MockPlane
from tests.fork_v1.wire_harness import PackagedServer, make_stdio_wire


class RecordedRequest:
    """A recorded HTTP request issued by ForkAPI."""

    def __init__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        data: Any = None,
        json_body: Any = None,
    ) -> None:
        self.method = method.upper()
        self.url = url
        parsed = urllib.parse.urlparse(url)
        self.path = parsed.path
        raw_params = urllib.parse.parse_qs(parsed.query)
        self.params = {k: v[0] if len(v) == 1 else v for k, v in raw_params.items()}
        self.headers = dict(headers)
        self.data = data
        self.body = json_body

    def __repr__(self) -> str:
        return f"<RecordedRequest {self.method} {self.path}>"


class MockForkAPIRouter:
    """Mock API router recording requests and providing configurable Django DRF responses."""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self._rules: list[dict[str, Any]] = []
        self.default_response: dict[str, Any] = {}
        self.default_status: int = 200
        self.confirm_count: int = 0

    def clear(self) -> None:
        self.requests.clear()
        self._rules.clear()
        self.confirm_count = 0

    @property
    def patch_count(self) -> int:
        return sum(1 for r in self.requests if r.method == "PATCH")

    @property
    def post_count(self) -> int:
        return sum(1 for r in self.requests if r.method == "POST")

    @property
    def delete_count(self) -> int:
        return sum(1 for r in self.requests if r.method == "DELETE")

    @property
    def get_count(self) -> int:
        return sum(1 for r in self.requests if r.method == "GET")

    def respond(
        self,
        method: str | None = None,
        path_matcher: str | Callable[[str], bool] | None = None,
        data: Any = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Register a mock response rule."""
        self._rules.append(
            {
                "method": method.upper() if method else None,
                "matcher": path_matcher,
                "data": data,
                "status_code": status_code,
                "headers": headers or {},
            }
        )

    def handle(self, request: requests.PreparedRequest) -> requests.Response:
        url = request.url or ""
        method = (request.method or "GET").upper()
        headers = dict(request.headers)

        body_data = request.body
        json_body = None
        if body_data is not None:
            if isinstance(body_data, bytes):
                try:
                    decoded = body_data.decode("utf-8")
                    json_body = json.loads(decoded)
                except Exception:
                    pass
            elif isinstance(body_data, str):
                try:
                    json_body = json.loads(body_data)
                except Exception:
                    pass

        recorded = RecordedRequest(
            method=method,
            url=url,
            headers=headers,
            data=body_data,
            json_body=json_body,
        )
        self.requests.append(recorded)

        # Match against registered rules (in reverse order so last registered matches first)
        for rule in reversed(self._rules):
            if rule["method"] and rule["method"] != method:
                continue
            matcher = rule["matcher"]
            if matcher:
                if callable(matcher):
                    if not matcher(recorded.path):
                        continue
                elif isinstance(matcher, str):
                    if matcher not in recorded.path and not recorded.path.endswith(matcher):
                        continue
            return self._build_response(rule["data"], rule["status_code"], rule["headers"], url)

        return self._build_response(self.default_response, self.default_status, {}, url)

    def _build_response(
        self,
        data: Any,
        status_code: int,
        headers: dict[str, str],
        url: str,
    ) -> requests.Response:
        resp = requests.Response()
        resp.status_code = status_code
        resp.url = url
        resp_headers = dict(headers)

        if isinstance(data, (dict, list)):
            content = json.dumps(data).encode("utf-8")
            resp_headers.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            content = data.encode("utf-8")
        elif isinstance(data, bytes):
            content = data
        else:
            content = b""

        resp.headers.update(resp_headers)
        resp.raw = io.BytesIO(content)
        resp._content = content
        return resp


@pytest.fixture
def api(monkeypatch):
    """Fixture providing a mock API recording requests and returning responses."""
    router = MockForkAPIRouter()

    def mock_send(self, request, **kwargs):
        return router.handle(request)

    monkeypatch.setattr(requests.Session, "send", mock_send)
    return router


@pytest.fixture
def fork_mcp(monkeypatch):
    """Provide a FastMCP server configured with fork-v1 profile."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.setenv("PLANE_API_KEY", "test-api-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-workspace")

    from plane_mcp.server import get_stdio_mcp

    return get_stdio_mcp()


@pytest.fixture
def call(fork_mcp):
    """Call a tool synchronously on the fork_mcp server, returning decoded result or raising on error."""

    def _call(tool: str, action: str | None = None, **kwargs) -> Any:
        args = dict(kwargs)
        if action is not None:
            args["action"] = action

        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(fork_mcp.call_tool(tool, args))
        finally:
            loop.close()

        if getattr(res, "is_error", False):
            msg = res.content[0].text if res.content else "Tool error"
            raise ToolError(msg)

        if res.content and len(res.content) > 0:
            text = getattr(res.content[0], "text", "")
            if text.startswith("Error: "):
                raise ToolError(text)

        if getattr(res, "structured_content", None) is not None:
            return res.structured_content

        if res.content and len(res.content) > 0:
            text = getattr(res.content[0], "text", "")
            try:
                return json.loads(text)
            except Exception:
                return text

        return None

    return _call


@pytest.fixture(scope="session")
def packaged(tmp_path_factory) -> PackagedServer:
    """The built wheel installed into a clean venv outside the source tree.

    Built once per test session: every wire child runs the installed entry
    point, never a local import of the working copy.
    """
    server = PackagedServer(tmp_path_factory.mktemp("packaged-wheel"))
    server.build()
    return server


@pytest.fixture
def mock_plane() -> MockPlane:
    """A controlled mock of the fork REST API and storage on loopback."""
    plane = MockPlane()
    plane.start()
    yield plane
    plane.stop()


@pytest.fixture
def wire(packaged, mock_plane, tmp_path):
    """A real MCP client over child stdio of the packaged server entry point."""
    session = make_stdio_wire(packaged, mock_plane, tmp_path)
    yield session
    session.close()
