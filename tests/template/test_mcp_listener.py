from __future__ import annotations

import asyncio
import importlib.util

from tests.conftest import REPO_ROOT

LAUNCHER = REPO_ROOT / "rootfs/etc/mem0-aio/serve_api.py"
POD_IP = "172.17.0.2"


def _load_launcher():
    spec = importlib.util.spec_from_file_location("mem0_aio_serve_api", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


serve_api = _load_launcher()


class RecordingApp:
    """An ASGI app that records the scopes it is handed."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def __call__(self, scope, receive, send) -> None:
        self.seen.append(scope.get("path", scope["type"]))


def call_guarded(scope: dict) -> tuple[list[str], list[dict]]:
    app = RecordingApp()
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(serve_api.mcp_only(app)(scope, receive, send))
    return app.seen, sent


def http_scope(path: str, port: int | None) -> dict:
    server = None if port is None else (POD_IP, port)
    return {"type": "http", "path": path, "server": server}


def test_listeners_default_to_a_loopback_api_and_an_open_mcp_port() -> None:
    defaults = [("127.0.0.1", 8765), ("0.0.0.0", 8766)]  # nosec B104

    assert serve_api.listeners({}) == defaults  # nosec B101
    blank = {"MEM0_API_HOST": "", "MEM0_MCP_HOST": ""}
    assert serve_api.listeners(blank) == defaults  # nosec B101
    swapped = {"MEM0_API_HOST": "0.0.0.0", "MEM0_MCP_HOST": "127.0.0.1"}  # nosec B104
    assert serve_api.listeners(swapped) == [  # nosec B101
        ("0.0.0.0", 8765),  # nosec B104
        ("127.0.0.1", 8766),
    ]


def test_mcp_paths_are_the_openmemory_mcp_routes_only() -> None:
    for path in (
        "/mcp/claude/http/default_user",
        "/mcp/claude/sse/default_user",
        "/mcp/messages/",
        "/mcp/claude/sse/default_user/messages/",
    ):
        assert serve_api.is_mcp_path(path), path  # nosec B101

    for path in (
        "/",
        "/docs",
        "/openapi.json",
        "/api/v1/config/",
        "/api/v1/backup/export",
        "/mcp",
        "/mcpx/claude/http/default_user",
        "/openmemory-api/mcp/claude/http/default_user",
        "/mcp/../api/v1/config/",
        "/mcp/./claude/http/default_user",
        "/mcp/claude/http/..",
    ):
        assert not serve_api.is_mcp_path(path), path  # nosec B101


def test_mcp_listener_refuses_every_path_but_mcp() -> None:
    for path in ("/api/v1/config/", "/docs", "/openapi.json", "/mcp/../api/v1/apps/"):
        seen, sent = call_guarded(http_scope(path, 8766))
        assert seen == [], path  # nosec B101
        assert sent[0]["status"] == 404, path  # nosec B101
        assert sent[1]["body"] == b'{"detail":"Not Found"}'  # nosec B101

    seen, sent = call_guarded(http_scope("/mcp/claude/http/default_user", 8766))
    assert seen == ["/mcp/claude/http/default_user"]  # nosec B101
    assert sent == []  # nosec B101


def test_api_listener_keeps_the_whole_api() -> None:
    for path in ("/api/v1/config/", "/docs", "/mcp/claude/sse/default_user"):
        seen, sent = call_guarded(http_scope(path, 8765))
        assert seen == [path]  # nosec B101
        assert sent == []  # nosec B101


def test_connection_on_an_unknown_listener_gets_mcp_only() -> None:
    seen, sent = call_guarded(http_scope("/api/v1/config/", None))
    assert seen == []  # nosec B101
    assert sent[0]["status"] == 404  # nosec B101

    seen, sent = call_guarded(http_scope("/api/v1/config/", 9999))
    assert seen == []  # nosec B101
    assert sent[0]["status"] == 404  # nosec B101


def test_websocket_off_mcp_is_closed_and_lifespan_passes_through() -> None:
    scope = {"type": "websocket", "path": "/ws", "server": (POD_IP, 8766)}
    seen, sent = call_guarded(scope)
    assert seen == []  # nosec B101
    assert sent == [{"type": "websocket.close", "code": 1008}]  # nosec B101

    seen, sent = call_guarded({"type": "lifespan"})
    assert seen == ["lifespan"]  # nosec B101
    assert sent == []  # nosec B101
