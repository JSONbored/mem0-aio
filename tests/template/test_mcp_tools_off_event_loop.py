"""The MCP tools run their blocking bodies off the event loop.

One uvicorn event loop serves the API, the MCP listener and the UI proxy. A tool whose body
calls the memory client (LLM fact extraction, embeddings, the vector store, SQLAlchemy)
directly on that loop holds every other client's request, even an MCP ``initialize``, for as
long as the local LLM takes. These tests apply the API patch to the pinned upstream source and
drive the patched module with its third-party and app imports stubbed out.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import shutil
import subprocess  # nosec B404
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from tests.conftest import API_SOURCE, REPO_ROOT

TOOLS = (
    "add_memories",
    "search_memory",
    "list_memories",
    "delete_memories",
    "delete_all_memories",
)
BLOCK_SECONDS = 2.0


@pytest.fixture(scope="module")
def patched_api(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Apply the API patch to the pinned upstream source and return the patched API directory."""
    if not API_SOURCE.exists():
        pytest.fail(
            "Mem0 source submodule is missing. Run 'git submodule update --init --recursive'."
        )
    if shutil.which("patch") is None:
        pytest.fail(
            "The 'patch' tool is required to apply docker/patches/openmemory-api.patch."
        )
    api = tmp_path_factory.mktemp("api") / "api"
    shutil.copytree(API_SOURCE, api)
    with (REPO_ROOT / "docker/patches/openmemory-api.patch").open("rb") as patch_file:
        subprocess.run(  # nosec B603 B607
            ["patch", "-s", "-l", "-p2"], cwd=api, stdin=patch_file, check=True
        )
    return api


class _Column:
    """A model attribute whose comparisons build filters the fake query ignores."""

    def __eq__(self, other):  # noqa: D105
        return True

    __hash__ = object.__hash__


class _Model:
    id = _Column()
    user_id = _Column()

    def __init__(self, **fields):
        self.__dict__.update(fields)


class _Query:
    def filter(self, *_args):
        return self

    def all(self):
        return []

    def first(self):
        return None


class _Session:
    def __init__(self):
        self.added: list = []
        self.committed = False

    def query(self, _model):
        return _Query()

    def add(self, row):
        self.added.append(row)

    def commit(self):
        self.committed = True

    def close(self):
        pass


def _stub_modules(memory_client) -> dict[str, types.ModuleType]:
    def module(name: str, **attrs) -> types.ModuleType:
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    class FastMCP:
        def __init__(self, name):
            self.name = name

        def tool(self, description=None):
            return lambda function: function

    class APIRouter:
        def __init__(self, prefix=""):
            self.prefix = prefix

        def _route(self, *_args, **_kwargs):
            return lambda function: function

        get = post = api_route = _route

    user = types.SimpleNamespace(id="user-row")
    app = types.SimpleNamespace(id="app-row", name="claude-code", is_active=True)

    return {
        "anyio": module("anyio"),
        "dotenv": module("dotenv", load_dotenv=lambda: None),
        "fastapi": module("fastapi", FastAPI=object, Request=object),
        "fastapi.routing": module("fastapi.routing", APIRouter=APIRouter),
        "mcp": module("mcp"),
        "mcp.server": module("mcp.server"),
        "mcp.server.fastmcp": module("mcp.server.fastmcp", FastMCP=FastMCP),
        "mcp.server.sse": module(
            "mcp.server.sse", SseServerTransport=lambda path: object()
        ),
        "mcp.server.streamable_http": module(
            "mcp.server.streamable_http", StreamableHTTPServerTransport=object
        ),
        "starlette": module("starlette"),
        "starlette.responses": module("starlette.responses", Response=object),
        "app": module("app"),
        "app.database": module("app.database", SessionLocal=_Session),
        "app.models": module(
            "app.models",
            Memory=_Model,
            MemoryAccessLog=_Model,
            MemoryState=types.SimpleNamespace(active="active", deleted="deleted"),
            MemoryStatusHistory=_Model,
        ),
        "app.utils": module("app.utils"),
        "app.utils.db": module(
            "app.utils.db", get_user_and_app=lambda db, user_id, app_id: (user, app)
        ),
        "app.utils.memory": module(
            "app.utils.memory", get_memory_client=lambda: memory_client
        ),
        "app.utils.permissions": module(
            "app.utils.permissions",
            check_memory_access_permissions=lambda db, memory, app_id: True,
        ),
    }


def _load_mcp_server(
    api: Path, monkeypatch: pytest.MonkeyPatch, memory_client
) -> types.ModuleType:
    for name, stub in _stub_modules(memory_client).items():
        monkeypatch.setitem(sys.modules, name, stub)
    spec = importlib.util.spec_from_file_location(
        "patched_mcp_server", api / "app/mcp_server.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _BlockingClient:
    """A memory client whose every call blocks the calling thread like a slow local LLM."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.started = threading.Event()
        self.calls: list[tuple[str, dict]] = []
        self.threads: list[str] = []

    def _block(self, name: str, **kwargs) -> None:
        self.calls.append((name, kwargs))
        self.threads.append(threading.current_thread().name)
        self.started.set()
        time.sleep(self.seconds)

    def add(self, text, **kwargs):
        self._block("add", text=text, **kwargs)
        return {"results": []}

    def get_all(self, **kwargs):
        self._block("get_all", **kwargs)
        return {"results": []}


def test_tool_wrappers_keep_their_names_and_signatures(
    patched_api: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_mcp_server(patched_api, monkeypatch, _BlockingClient(0))

    expected = {
        "add_memories": "(text: str, infer: bool = True) -> str",
        "search_memory": "(query: str) -> str",
        "list_memories": "() -> str",
        "delete_memories": "(memory_ids: list[str]) -> str",
        "delete_all_memories": "() -> str",
    }
    for name in TOOLS:
        tool = getattr(module, name)
        assert inspect.iscoroutinefunction(tool), name  # nosec B101
        assert str(inspect.signature(tool)) == expected[name], name  # nosec B101
        body = getattr(module, f"_{name}")
        assert not inspect.iscoroutinefunction(body), name  # nosec B101
        assert "asyncio.to_thread" in inspect.getsource(tool), name  # nosec B101


@pytest.mark.parametrize(
    ("tool", "args", "client_call"),
    [
        ("add_memories", ("I prefer dark roast",), "add"),
        ("list_memories", (), "get_all"),
    ],
)
def test_a_blocking_tool_leaves_the_event_loop_responsive(
    patched_api: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: tuple,
    client_call: str,
) -> None:
    client = _BlockingClient(BLOCK_SECONDS)
    module = _load_mcp_server(patched_api, monkeypatch, client)

    async def lightweight_request() -> float:
        started = time.monotonic()
        await asyncio.sleep(0.01)
        return time.monotonic() - started

    async def scenario():
        # The request handler sets the context per request; the tool task inherits it.
        module.user_id_var.set("default_user")
        module.client_name_var.set("claude-code")
        call = asyncio.create_task(getattr(module, tool)(*args))
        while not client.started.is_set():
            await asyncio.sleep(0.005)
            assert (
                not call.done()
            ), "the tool ran to completion on the event loop"  # nosec B101
        # The memory client is now blocking; a concurrent request must still be served.
        latency = await lightweight_request()
        still_running = not call.done()
        result = await call
        return latency, still_running, result

    began = time.monotonic()
    latency, still_running, result = asyncio.run(scenario())
    total = time.monotonic() - began

    assert latency < BLOCK_SECONDS / 4, latency  # nosec B101
    assert still_running  # nosec B101
    assert total >= BLOCK_SECONDS  # nosec B101
    assert client.threads[0] != threading.main_thread().name  # nosec B101
    name, kwargs = client.calls[0]
    assert name == client_call  # nosec B101
    if tool == "add_memories":
        assert json.loads(result) == {"results": []}  # nosec B101
        assert kwargs["user_id"] == "default_user"  # nosec B101
        assert kwargs["metadata"]["mcp_client"] == "claude-code"  # nosec B101
        assert kwargs["infer"] is True  # nosec B101
    else:
        assert json.loads(result) == []  # nosec B101
        assert kwargs == {"filters": {"user_id": "default_user"}}  # nosec B101


def test_tools_still_refuse_a_request_without_its_context(
    patched_api: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BlockingClient(0)
    module = _load_mcp_server(patched_api, monkeypatch, client)

    async def scenario():
        module.client_name_var.set("claude-code")
        return await module.add_memories("anything")

    assert asyncio.run(scenario()) == "Error: user_id not provided"  # nosec B101
    assert client.calls == []  # nosec B101


def test_concurrent_first_calls_build_one_memory_client(
    patched_api: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds: list[dict] = []
    gate = threading.Barrier(4)

    class Memory:
        @classmethod
        def from_config(cls, config_dict):
            builds.append(config_dict)
            time.sleep(0.2)
            return cls()

    def session_local():
        raise RuntimeError("no database in this test")

    stubs = {
        "app": types.ModuleType("app"),
        "app.database": types.SimpleNamespace(SessionLocal=session_local),
        "app.models": types.SimpleNamespace(Config=object),
        "mem0": types.SimpleNamespace(Memory=Memory),
    }
    for name, stub in stubs.items():
        monkeypatch.setitem(sys.modules, name, stub)
    spec = importlib.util.spec_from_file_location(
        "patched_memory", patched_api / "app/utils/memory.py"
    )
    memory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(memory)

    clients: list = []

    def first_call() -> None:
        gate.wait()
        clients.append(memory.get_memory_client())

    threads = [threading.Thread(target=first_call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(builds) == 1  # nosec B101
    assert len(clients) == 4  # nosec B101
    assert all(client is clients[0] for client in clients)  # nosec B101
    assert isinstance(clients[0], Memory)  # nosec B101


def test_sqlite_writers_wait_out_a_categorization_instead_of_failing(
    patched_api: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engines: list[tuple[str, dict]] = []

    def create_engine(url, **kwargs):
        engines.append((url, kwargs))
        return object()

    stubs = {
        "dotenv": types.SimpleNamespace(load_dotenv=lambda: None),
        "sqlalchemy": types.SimpleNamespace(create_engine=create_engine),
        "sqlalchemy.orm": types.SimpleNamespace(
            declarative_base=lambda: object, sessionmaker=lambda **kwargs: object
        ),
    }
    for name, stub in stubs.items():
        monkeypatch.setitem(sys.modules, name, stub)

    for url in ("sqlite:////mem0/storage/openmemory.db", "postgresql://db/mem0"):
        monkeypatch.setenv("DATABASE_URL", url)
        spec = importlib.util.spec_from_file_location(
            "patched_database", patched_api / "app/database.py"
        )
        spec.loader.exec_module(importlib.util.module_from_spec(spec))

    (sqlite_url, sqlite_kwargs), (pg_url, pg_kwargs) = engines
    connect_args = sqlite_kwargs["connect_args"]
    assert connect_args["check_same_thread"] is False  # nosec B101
    # pysqlite's 5 s default would fail a writer behind one local-LLM categorization.
    assert connect_args["timeout"] >= 300  # nosec B101
    assert pg_kwargs == {}  # nosec B101
