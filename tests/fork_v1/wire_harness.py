"""Run the *packaged* plane-mcp-server as a child process and talk real MCP.

The wire regression and the live smoke both drive the server exactly the way a
MCP client would: the built wheel is installed into a clean virtualenv outside
the source tree, its `plane-mcp-server` entry point runs as a child process
(stdio or streamable HTTP), and the tests speak the MCP protocol to it. No
in-process `call_tool`, no monkeypatched credentials: everything crosses a
real process boundary and a real wire.

Child environments are built from explicit values only. Nothing is inherited
from the parent process, so a stale PLANE_INTERNAL_BASE_URL or any ambient
credential can never reach a child, and the child stderr is captured so tests
can prove no credential is ever logged.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

REPO_ROOT = Path(__file__).resolve().parents[2]

TOOL_CALL_TIMEOUT = timedelta(seconds=120)


class ToolCallError(Exception):
    """A tool result carrying an error (isError or the Error: text protocol)."""


# --------------------------------------------------------------------- decode


def decode_call_result(result: types.CallToolResult) -> Any:
    """Decode a raw MCP tool result the way the catalogue contract defines it.

    - `isError` or a text block starting with ``Error: `` is a tool error.
    - A structured content object decodes to its dict as-is.
    - Otherwise the first text block carries the value as JSON (lists travel
      this way) or, when it is not JSON, as the plain text itself.
    - A result with no content and no structured content decodes to None.
    """
    texts = [block.text for block in result.content if getattr(block, "text", None) is not None]

    if result.isError:
        raise ToolCallError(texts[0] if texts else "tool error")

    if texts and texts[0].startswith("Error: "):
        raise ToolCallError(texts[0])

    if result.structuredContent is not None:
        return result.structuredContent

    if not texts:
        return None

    try:
        return json.loads(texts[0])
    except ValueError:
        return texts[0]


# ------------------------------------------------------------------ packaging


class PackagedServer:
    """The built wheel installed into a clean venv outside the source tree."""

    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self.venv_dir = workdir / "venv"
        self.python = self.venv_dir / "bin" / "python"
        self.entrypoint = self.venv_dir / "bin" / "plane-mcp-server"
        self.wheel: Path | None = None
        self.import_path: str | None = None

    def build(self) -> None:
        dist = self.workdir / "dist"
        self._run(["uv", "build", "--wheel", "--out-dir", str(dist)], cwd=REPO_ROOT)
        wheels = sorted(dist.glob("*.whl"))
        if not wheels:
            raise RuntimeError("uv build produced no wheel")
        self.wheel = wheels[-1]

        self._run(["uv", "venv", "--python", "3.12", str(self.venv_dir)])
        self._run(["uv", "pip", "install", "--python", str(self.python), str(self.wheel)])

        # The child must import the installed wheel, never the source tree.
        outside = self.workdir / "outside-source-tree"
        outside.mkdir(exist_ok=True)
        probe = subprocess.run(
            [str(self.python), "-c", "import plane_mcp; print(plane_mcp.__file__)"],
            cwd=outside,
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            raise RuntimeError(f"installed wheel is not importable: {probe.stderr.strip()}")
        self.import_path = probe.stdout.strip()
        if not self.import_path.startswith(str(self.venv_dir)):
            raise RuntimeError(f"plane_mcp resolved to {self.import_path}, outside the clean venv")

    @staticmethod
    def _run(command: list[str], cwd: Path | None = None) -> None:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"{' '.join(command[:3])}... failed:\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")


def child_env(values: dict[str, str]) -> dict[str, str]:
    """An explicit child environment: only PATH/HOME/LANG plus given values.

    Never derived from os.environ, so no ambient PLANE_* variable (including a
    stale PLANE_INTERNAL_BASE_URL) can leak into a child process.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    env.update(values)
    return env


def fork_env(
    *,
    base_url: str,
    api_key: str,
    workspace_slug: str,
    storage_origins: str,
    http_host: str | None = None,
    http_port: int | None = None,
) -> dict[str, str]:
    """The explicit environment for a fork-v1 child process.

    Deliberately sets no PLANE_API_PROFILE and no PLANE_OAUTH_PROVIDER_*: the
    packaged default must serve the fork catalogue over PAT alone, so these
    children also prove a fork installation needs neither.
    """
    values = {
        "PLANE_API_KEY": api_key,
        "PLANE_WORKSPACE_SLUG": workspace_slug,
        "PLANE_BASE_URL": base_url,
        "PLANE_ASSET_STORAGE_ORIGINS": storage_origins,
    }
    if http_host is not None:
        values["PLANE_HTTP_HOST"] = http_host
    if http_port is not None:
        values["PLANE_HTTP_PORT"] = str(http_port)
    return child_env(values)


# ------------------------------------------------------------------- stdio


class StdioWire:
    """A real MCP client session over child stdio of the packaged entry point.

    Owns a background event loop thread so sync tests can call tools without
    asyncio plumbing. The child stderr is captured to a file for credential
    leak assertions.
    """

    def __init__(self, packaged: PackagedServer, env: dict[str, str], cwd: Path) -> None:
        self.stderr_path = cwd / f"stdio-stderr-{id(self)}.log"
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._session: ClientSession | None = None
        self._ready = threading.Event()
        self._failure: BaseException | None = None
        asyncio.run_coroutine_threadsafe(self._connect(packaged, env, cwd), self._loop)
        if not self._ready.wait(timeout=60):
            raise RuntimeError(f"stdio child did not initialize: {self.read_stderr()[-2000:]}")
        if self._failure is not None:
            raise RuntimeError(f"stdio child failed to start: {self._failure}") from self._failure

    async def _connect(self, packaged: PackagedServer, env: dict[str, str], cwd: Path) -> None:
        try:
            params = StdioServerParameters(
                command=str(packaged.entrypoint),
                args=["stdio"],
                env=env,
                cwd=str(cwd),
            )
            self._errlog = open(self.stderr_path, "w", encoding="utf-8", buffering=1)
            self._streams = stdio_client(params, errlog=self._errlog)
            read, write = await self._streams.__aenter__()
            self._cm = ClientSession(read, write)
            self._session = await self._cm.__aenter__()
            await self._session.initialize()
        except BaseException as exc:  # noqa: BLE001 - reported to the constructor
            self._failure = exc
        finally:
            self._ready.set()

    def call(self, tool: str, **arguments: Any) -> Any:
        """Call a tool and return the decoded value (raises ToolCallError)."""
        result = self.call_raw(tool, **arguments)
        return decode_call_result(result)

    def call_raw(self, tool: str, **arguments: Any) -> types.CallToolResult:
        if self._session is None:
            raise RuntimeError("stdio session is not connected")
        future = asyncio.run_coroutine_threadsafe(
            self._session.call_tool(tool, arguments, read_timeout_seconds=TOOL_CALL_TIMEOUT),
            self._loop,
        )
        return future.result(timeout=TOOL_CALL_TIMEOUT.total_seconds() + 30)

    def list_tool_names(self) -> set[str]:
        if self._session is None:
            raise RuntimeError("stdio session is not connected")
        future = asyncio.run_coroutine_threadsafe(self._session.list_tools(), self._loop)
        result = future.result(timeout=60)
        return {tool.name for tool in result.tools}

    def read_stderr(self) -> str:
        errlog = getattr(self, "_errlog", None)
        if errlog is not None and not errlog.closed:
            errlog.flush()
        return self.stderr_path.read_text(encoding="utf-8", errors="replace") if self.stderr_path.exists() else ""

    def close(self) -> None:
        async def _shutdown() -> None:
            try:
                await self._cm.__aexit__(None, None, None)
            finally:
                await self._streams.__aexit__(None, None, None)

        try:
            asyncio.run_coroutine_threadsafe(_shutdown(), self._loop).result(timeout=30)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()


# ----------------------------------------------------------------- stdio runs


@asynccontextmanager
async def stdio_session(packaged: PackagedServer, env: dict[str, str], cwd: Path):
    """A raw ClientSession over the packaged stdio child (async contexts)."""
    stderr_path = cwd / "stdio-stderr-async.log"
    params = StdioServerParameters(command=str(packaged.entrypoint), args=["stdio"], env=env, cwd=str(cwd))
    with open(stderr_path, "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                session.stderr_path = stderr_path  # type: ignore[attr-defined]
                yield session


# ----------------------------------------------------------------------- http


class HttpServerChild:
    """The packaged `plane-mcp-server http` entry point on a loopback port."""

    def __init__(self, packaged: PackagedServer, env: dict[str, str], cwd: Path, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.mcp_url = f"{self.base_url}/http/api-key/mcp"
        self.stderr_path = cwd / "http-stderr.log"
        self._stderr_file = open(self.stderr_path, "w", encoding="utf-8")
        self._process = subprocess.Popen(
            [str(packaged.entrypoint), "http"],
            env=env,
            cwd=cwd,
            stdout=self._stderr_file,
            stderr=self._stderr_file,
        )
        self._await_ready()

    def _await_ready(self, timeout: float = 60.0) -> None:
        import socket

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f"http child exited early:\n{self.read_stderr()[-2000:]}")
            try:
                with socket.create_connection((self.host, self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError(f"http child did not open {self.base_url}:\n{self.read_stderr()[-2000:]}")

    def read_stderr(self) -> str:
        self._stderr_file.flush()
        return self.stderr_path.read_text(encoding="utf-8", errors="replace") if self.stderr_path.exists() else ""

    def close(self) -> None:
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=5)
        self._stderr_file.close()


async def http_call(mcp_url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any]) -> Any:
    """One streamable-HTTP MCP tool call through a real network client."""
    async with create_mcp_http_client(headers=headers) as http_client:
        async with streamable_http_client(mcp_url, http_client=http_client) as (read, write, _get_session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, arguments, read_timeout_seconds=TOOL_CALL_TIMEOUT)
                return decode_call_result(result)


async def http_tool_names(mcp_url: str, headers: dict[str, str]) -> set[str]:
    async with create_mcp_http_client(headers=headers) as http_client:
        async with streamable_http_client(mcp_url, http_client=http_client) as (read, write, _get_session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return {tool.name for tool in result.tools}


# ------------------------------------------------------------------ fixtures


def make_stdio_wire(packaged: PackagedServer, mock: Any, cwd: Path) -> StdioWire:
    """A stdio wire against the mock Plane (offline regression)."""
    env = fork_env(
        base_url=mock.base_url,
        api_key=mock.api_key,
        workspace_slug=mock.workspace_slug,
        storage_origins=mock.storage_origin,
    )
    return StdioWire(packaged, env, cwd)


def make_http_child(packaged: PackagedServer, mock: Any, cwd: Path, port: int) -> HttpServerChild:
    env = fork_env(
        base_url=mock.base_url,
        api_key=mock.api_key,
        workspace_slug=mock.workspace_slug,
        storage_origins=mock.storage_origin,
        http_host="127.0.0.1",
        http_port=port,
    )
    return HttpServerChild(packaged, env, cwd, "127.0.0.1", port)


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Guard against accidental credential logging helpers.
SECRET_SCAN_NOTE = "child logs must never contain the API key"


def assert_no_secret_in_logs(secret: str, *texts: str) -> None:
    for text in texts:
        assert secret not in text, SECRET_SCAN_NOTE


# Re-export for convenience in tests.
__all__ = [
    "HttpServerChild",
    "PackagedServer",
    "StdioWire",
    "ToolCallError",
    "assert_no_secret_in_logs",
    "child_env",
    "decode_call_result",
    "fork_env",
    "free_port",
    "http_call",
    "http_tool_names",
    "make_http_child",
    "make_stdio_wire",
    "stdio_session",
]
