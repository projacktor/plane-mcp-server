"""HTTP transport composition per API profile.

The fork-v1 profile is the default (PLANE_API_PROFILE unset or blank): the HTTP
mode mounts only the API-key (PAT) header transport and must not build OAuth or
SSE apps at all, so a fork installation starts with no PLANE_OAUTH_PROVIDER_*
variable. The cloud profile is the explicit opt-in that keeps all three mounts.
These tests pin the composition of the ASGI app without binding a socket; the
real-network behaviour is covered by the wire regression and the live smoke.
"""

from __future__ import annotations

from starlette.routing import Mount

OAUTH_ENV_VARS = (
    "PLANE_OAUTH_PROVIDER_CLIENT_ID",
    "PLANE_OAUTH_PROVIDER_CLIENT_SECRET",
    "PLANE_OAUTH_PROVIDER_BASE_URL",
    "PLANE_OAUTH_PROVIDER_ENABLE_CIMD",
)


def _mount_paths(app) -> list[str]:
    return [route.path for route in app.routes if isinstance(route, Mount)]


def _route_paths(app) -> list[str]:
    return [getattr(route, "path", "") for route in app.routes]


def _unset_profile_and_oauth(monkeypatch) -> None:
    monkeypatch.delenv("PLANE_API_PROFILE", raising=False)
    for name in OAUTH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_default_http_app_mounts_only_header_transport(monkeypatch):
    _unset_profile_and_oauth(monkeypatch)

    from plane_mcp.__main__ import build_http_app

    app = build_http_app("")

    assert _mount_paths(app) == ["/http/api-key"]
    # No OAuth well-known metadata for either transport.
    assert not [p for p in _route_paths(app) if ".well-known" in p]


def test_default_http_app_exposes_api_key_mcp_route(monkeypatch):
    """The PAT endpoint /http/api-key/mcp is really mounted, not just the mount dir."""
    _unset_profile_and_oauth(monkeypatch)

    from starlette.testclient import TestClient

    from plane_mcp.__main__ import build_http_app

    app = build_http_app("")
    with TestClient(app) as client:
        response = client.post("/http/api-key/mcp")

    # The route answers (401 without PAT headers); a missing route would 404.
    assert response.status_code != 404


def test_default_http_app_never_builds_oauth_apps(monkeypatch):
    _unset_profile_and_oauth(monkeypatch)

    import plane_mcp.__main__ as main_module

    def _forbidden(*args, **kwargs):
        raise AssertionError("get_oauth_mcp must not be called under the default profile")

    monkeypatch.setattr(main_module, "get_oauth_mcp", _forbidden)

    app = main_module.build_http_app("")
    assert _mount_paths(app) == ["/http/api-key"]


def test_explicit_fork_v1_http_app_matches_the_default(monkeypatch):
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    for name in OAUTH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    from plane_mcp.__main__ import build_http_app

    app = build_http_app("")
    assert _mount_paths(app) == ["/http/api-key"]


def test_http_startup_without_profile_needs_no_oauth_env(monkeypatch):
    """`plane-mcp-server http` with no PLANE_API_PROFILE and no OAuth env
    starts the PAT-only app."""
    _unset_profile_and_oauth(monkeypatch)
    monkeypatch.setenv("PLANE_API_KEY", "k")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")

    import plane_mcp.__main__ as main_module

    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured["app"] = app

    monkeypatch.setattr(main_module.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setattr("sys.argv", ["plane-mcp-server", "http"])

    main_module.main()

    assert _mount_paths(captured["app"]) == ["/http/api-key"]


class _FakeApp:
    async def lifespan(self, app):
        yield

    def http_app(self, **kwargs):
        return _FakeApp()


class _FakeAuth:
    @staticmethod
    def get_well_known_routes(mcp_path):
        return []


class _FakeAuthMcp(_FakeApp):
    def __init__(self, *args, **kwargs):
        self.auth = _FakeAuth()


def test_cloud_profile_http_app_is_unchanged(monkeypatch):
    monkeypatch.setenv("PLANE_API_PROFILE", "cloud")

    import plane_mcp.__main__ as main_module

    monkeypatch.setattr(main_module, "get_oauth_mcp", lambda base_path: _FakeAuthMcp())

    app = main_module.build_http_app("")

    # Starlette normalizes Mount("/") to the empty root path.
    assert _mount_paths(app) == ["/http/api-key", "/http", ""]


def test_default_alias_http_app_keeps_the_cloud_mounts(monkeypatch):
    """PLANE_API_PROFILE=default is the deprecated alias for 'cloud' here too."""
    monkeypatch.setenv("PLANE_API_PROFILE", "default")

    import plane_mcp.__main__ as main_module

    monkeypatch.setattr(main_module, "get_oauth_mcp", lambda base_path: _FakeAuthMcp())

    app = main_module.build_http_app("")
    assert _mount_paths(app) == ["/http/api-key", "/http", ""]


def test_http_bind_address_is_configurable(monkeypatch):
    """PLANE_HTTP_HOST / PLANE_HTTP_PORT override the uvicorn bind."""
    _unset_profile_and_oauth(monkeypatch)
    monkeypatch.setenv("PLANE_API_KEY", "k")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")
    monkeypatch.setenv("PLANE_HTTP_HOST", "127.0.0.1")
    monkeypatch.setenv("PLANE_HTTP_PORT", "8212")

    import plane_mcp.__main__ as main_module

    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(main_module.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setattr(main_module, "build_http_app", lambda prefix: object())
    monkeypatch.setattr("sys.argv", ["plane-mcp-server", "http"])

    main_module.main()

    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8212


def test_http_bind_defaults_are_preserved(monkeypatch):
    _unset_profile_and_oauth(monkeypatch)
    monkeypatch.setenv("PLANE_API_KEY", "k")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")
    monkeypatch.delenv("PLANE_HTTP_HOST", raising=False)
    monkeypatch.delenv("PLANE_HTTP_PORT", raising=False)

    import plane_mcp.__main__ as main_module

    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(main_module.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setattr(main_module, "build_http_app", lambda prefix: object())
    monkeypatch.setattr("sys.argv", ["plane-mcp-server", "http"])

    main_module.main()

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8211
