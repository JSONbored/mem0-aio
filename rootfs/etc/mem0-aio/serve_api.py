"""Run the OpenMemory API with a second listener that serves only MCP.

The API keeps its listener on MEM0_API_HOST:8765, which the web UI proxies under
/openmemory-api. A second listener on MEM0_MCP_HOST:8766 answers only OpenMemory's MCP
routes under /mcp/: Streamable HTTP at /mcp/<client>/http/<user_id>, and SSE at
/mcp/<client>/sse/<user_id> with its /mcp/messages/ posts. Both bind 127.0.0.1 unless
configured otherwise, so reaching either from outside the container is an operator's
explicit choice, and publishing 8766 hands MCP clients the memory tools without the
REST, configuration and backup endpoints. One process serves both sockets, so MCP and
the API share one memory client and one database engine.
"""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Mapping

API_PORT = 8765
MCP_PORT = 8766
MCP_PREFIX = "/mcp/"
NOT_FOUND = b'{"detail":"Not Found"}'


def listeners(environ: Mapping[str, str]) -> list[tuple[str, int]]:
    """The (host, port) pairs to bind: the full API first, then the MCP-only one."""
    return [
        (environ.get("MEM0_API_HOST") or "127.0.0.1", API_PORT),
        (environ.get("MEM0_MCP_HOST") or "127.0.0.1", MCP_PORT),
    ]


def is_mcp_path(path: str) -> bool:
    """Whether a request path is under OpenMemory's MCP routes, with no dot segment."""
    if not path.startswith(MCP_PREFIX):
        return False
    return not any(segment in {".", ".."} for segment in path.split("/"))


def mcp_only(app, api_port: int = API_PORT):
    """Limit every connection that did not arrive on the API port to MCP paths.

    uvicorn sets scope["server"] to the (host, port) a connection was accepted on, so
    the guard reads no header a client could forge. A request on another listener
    for any other path gets a 404 and a WebSocket is closed, without reaching the
    app. Lifespan events pass through unchanged.
    """

    async def guarded(scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            await app(scope, receive, send)
            return
        server = scope.get("server")
        if (server and server[1] == api_port) or is_mcp_path(scope.get("path", "")):
            await app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(NOT_FOUND)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": NOT_FOUND})

    return guarded


def bind(host: str, port: int) -> socket.socket:
    """A TCP socket bound to host:port the way uvicorn's Config.bind_socket binds."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family=family)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def serve() -> None:
    import uvicorn

    # `uvicorn main:app` imports the app from the working directory (/app/api).
    sys.path.insert(0, os.getcwd())
    from main import app

    sockets = [bind(host, port) for host, port in listeners(os.environ)]
    uvicorn.Server(uvicorn.Config(mcp_only(app))).run(sockets=sockets)


if __name__ == "__main__":
    serve()
