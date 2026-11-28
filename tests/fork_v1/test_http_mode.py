"""HTTP transport composition per API profile.

Under fork-v1 the OAuth provider is refused, so the HTTP mode must mount only
the API-key (PAT) header transport and must not build OAuth or SSE apps at all.
These tests pin the composition of the ASGI app without binding a socket; the
real-network behaviour is covered by the wire regression and the live smoke.
"""

from __future__ import annotations

from starlette.routing import Mount


def _mount_paths(app) -> list[str]:
    return [route.path for route in app.routes if isinstance(route, Mount)]


def _route_paths(app) -> list[str]:
    return [getattr(route, "path", "") for route in app.routes]


def test_fork_v1_http_app_mounts_only_header_transport(monkeypatch):
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    monkeypatch.delenv("PLANE_OAUTH_PROVIDER_BASE_URL", raising=False)

    from plane_mcp.__main__ import build_http_app

    app = build_http_app("")

    assert _mount_paths(app) == ["/http/api-key"]
    # No OAuth well-known metadata for either transport.
    assert not [p for p in _route_paths(app) if ".well-known" in p]


def test_fork_v1_http_app_never_builds_oauth_apps(monkeypatch):
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")

    import plane_mcp.__main__ as main_module

    def _forbidden(*args, **kwargs):
        raise AssertionError("get_oauth_mcp must not be called under fork-v1")

    monkeypatch.setattr(main_module, "get_oauth_mcp", _forbidden)

    app = main_module.build_http_app("")
    assert _mount_paths(app) == ["/http/api-key"]


def test_fork_v1_http_app_needs_no_oauth_configuration(monkeypatch):
    """The fork profile must start from no OAuth env at all."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
    for name in (
        "PLANE_OAUTH_PROVIDER_CLIENT_ID",
        "PLANE_OAUTH_PROVIDER_CLIENT_SECRET",
        "PLANE_OAUTH_PROVIDER_BASE_URL",
        "PLANE_OAUTH_PROVIDER_ENABLE_CIMD",
    ):
        monkeypatch.delenv(name, raising=False)

    from plane_mcp.__main__ import build_http_app

    app = build_http_app("")
    assert _mount_paths(app) == ["/http/api-key"]


def test_default_profile_http_app_is_unchanged(monkeypatch):
    monkeypatch.setenv("PLANE_API_PROFILE", "default")

    import plane_mcp.__main__ as main_module

    class FakeApp:
        async def lifespan(self, app):
            yield

        def http_app(self, **kwargs):
            return FakeApp()

    class FakeAuth:
        @staticmethod
        def get_well_known_routes(mcp_path):
            return []

    class FakeAuthMcp(FakeApp):
        def __init__(self, *args, **kwargs):
            self.auth = FakeAuth()

    monkeypatch.setattr(main_module, "get_oauth_mcp", lambda base_path: FakeAuthMcp())

    app = main_module.build_http_app("")

    # Starlette normalizes Mount("/") to the empty root path.
    assert _mount_paths(app) == ["/http/api-key", "/http", ""]


def test_http_bind_address_is_configurable(monkeypatch):
    """PLANE_HTTP_HOST / PLANE_HTTP_PORT override the uvicorn bind."""
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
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
    monkeypatch.setenv("PLANE_API_PROFILE", "fork-v1")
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
