from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager

import pytest

from tests.conftest import IMAGE_TAG
from tests.helpers import (
    container_path_exists,
    docker_volume,
    reserve_host_port,
    run_command,
)

pytestmark = pytest.mark.integration

MCP_TOOLS = {
    "add_memories",
    "search_memory",
    "list_memories",
    "delete_memories",
    "delete_all_memories",
}


def logs(name: str) -> str:
    result = run_command(["docker", "logs", name], check=False)
    return result.stdout + result.stderr


def mcp_post(mcp_port: int, payload: dict) -> dict:
    """One Streamable HTTP MCP request; stateless OpenMemory answers in JSON."""
    result = run_command(
        [
            "curl",
            "-fsS",
            "-X",
            "POST",
            "-H",
            "Content-Type: application/json",
            "-H",
            "Accept: application/json, text/event-stream",
            "-d",
            json.dumps(payload),
            f"http://127.0.0.1:{mcp_port}/mcp/pytest/http/default_user",
        ]
    )
    return json.loads(result.stdout)


def http_status(url: str) -> str:
    return run_command(
        ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", url]
    ).stdout


def wait_for_ready(name: str, ui_port: int, api_port: int, qdrant_port: int) -> None:
    deadline = time.time() + 240
    while time.time() < deadline:
        status = run_command(
            ["docker", "inspect", "-f", "{{.State.Status}}", name],
            check=False,
        ).stdout.strip()
        if status != "running":
            raise AssertionError(f"{name} stopped before becoming ready.\n{logs(name)}")

        if (
            run_command(
                ["curl", "-fsS", f"http://127.0.0.1:{ui_port}/"], check=False
            ).returncode
            == 0
            and run_command(
                ["curl", "-fsS", f"http://127.0.0.1:{api_port}/api/v1/config/"],
                check=False,
            ).returncode
            == 0
            and run_command(
                ["curl", "-fsS", f"http://127.0.0.1:{qdrant_port}/readyz"],
                check=False,
            ).returncode
            == 0
        ):
            return
        time.sleep(2)

    raise AssertionError(f"{name} did not become ready.\n{logs(name)}")


@contextmanager
def container(storage_volume: str):
    name = f"mem0-aio-pytest-{uuid.uuid4().hex[:10]}"
    ui_port = reserve_host_port()
    api_port = reserve_host_port()
    qdrant_port = reserve_host_port()
    mcp_port = reserve_host_port()
    command = [
        "docker",
        "run",
        "-d",
        "--platform",
        "linux/amd64",
        "--name",
        name,
        "-p",
        f"{ui_port}:3000",
        "-p",
        f"{api_port}:8765",
        "-e",
        "MEM0_API_HOST=0.0.0.0",
        "-e",
        "MEM0_MCP_HOST=0.0.0.0",
        "-p",
        f"{qdrant_port}:6333",
        "-p",
        f"{mcp_port}:8766",
        "-v",
        f"{storage_volume}:/mem0/storage",
        IMAGE_TAG,
    ]
    run_command(command)
    try:
        yield name, ui_port, api_port, qdrant_port, mcp_port
    finally:
        run_command(["docker", "rm", "-f", name], check=False)


def test_happy_path_boot_and_restart(built_image: str) -> None:
    with docker_volume("mem0-aio-storage") as storage_volume:
        with container(storage_volume) as (
            name,
            ui_port,
            api_port,
            qdrant_port,
            mcp_port,
        ):
            wait_for_ready(name, ui_port, api_port, qdrant_port)
            run_command(
                [
                    "docker",
                    "exec",
                    name,
                    "/opt/venv/bin/python",
                    "-c",
                    "from google import genai",
                ]
            )
            sdk = run_command(
                [
                    "docker",
                    "exec",
                    name,
                    "/opt/venv/bin/python",
                    "-c",
                    "import mem0.configs.base as b, mem0.memory.telemetry as t; "
                    "print(b.mem0_dir, t.MEM0_TELEMETRY)",
                ]
            ).stdout.split()
            assert sdk == ["/mem0/storage/mem0", "False"]  # nosec B101
            run_command(
                [
                    "curl",
                    "-fsS",
                    f"http://127.0.0.1:{ui_port}/openmemory-api/api/v1/config",
                ]
            )
            memory_proxy_status = run_command(
                [
                    "curl",
                    "-sS",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    "-X",
                    "POST",
                    "-H",
                    "Content-Type: application/json",
                    "-d",
                    "{}",
                    f"http://127.0.0.1:{ui_port}/openmemory-api/api/v1/memories",
                ]
            ).stdout
            assert memory_proxy_status == "422"  # nosec B101

            initialized = mcp_post(
                mcp_port,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "0"},
                    },
                },
            )
            server_info = initialized["result"]["serverInfo"]
            assert server_info["name"] == "mem0-mcp-server"  # nosec B101
            listed = mcp_post(
                mcp_port,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            tools = {tool["name"] for tool in listed["result"]["tools"]}
            assert MCP_TOOLS <= tools  # nosec B101
            # Stateless OpenMemory keeps no stream for server-initiated messages, so the optional
            # GET answers 405 at once (MCP spec) instead of holding the request with no reply,
            # which stalled strict clients that open that stream after initializing.
            get_stream = run_command(
                [
                    "curl",
                    "-sS",
                    "--max-time",
                    "10",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    "-H",
                    "Accept: text/event-stream",
                    f"http://127.0.0.1:{mcp_port}/mcp/pytest/http/default_user",
                ],
                check=False,
            ).stdout
            assert get_stream == "405"  # nosec B101
            for path in ("/api/v1/config/", "/api/v1/memories/", "/docs"):
                status = http_status(f"http://127.0.0.1:{mcp_port}{path}")
                assert status == "404", path  # nosec B101
            assert container_path_exists(
                name, "/mem0/storage/openmemory.db"
            )  # nosec B101

            run_command(["docker", "restart", name])
            wait_for_ready(name, ui_port, api_port, qdrant_port)
            assert container_path_exists(
                name, "/mem0/storage/openmemory.db"
            )  # nosec B101


def test_competing_vector_store_config_exits(built_image: str) -> None:
    name = f"mem0-aio-invalid-vector-{uuid.uuid4().hex[:10]}"
    result = run_command(
        [
            "docker",
            "run",
            "--name",
            name,
            "--platform",
            "linux/amd64",
            "-e",
            "REDIS_URL=redis://redis:6379/0",
            "-e",
            "PG_HOST=postgres",
            "-e",
            "PG_PORT=5432",
            "-e",
            "QDRANT_URL=http://qdrant:6333",
            built_image,
        ],
        check=False,
    )
    try:
        output = result.stdout + result.stderr
        assert result.returncode == 1  # nosec B101
        assert "choose exactly one vector store backend" in output  # nosec B101
        assert "redis pgvector qdrant" in output  # nosec B101
    finally:
        run_command(["docker", "rm", "-f", name], check=False)


JUNE_IMAGE = "jsonbored/mem0-aio:v2.0.7-aio.1"  # bundled Qdrant 1.17.1


def qdrant_json(port: int, path: str, method: str = "GET", body: str = "") -> dict:
    command = ["curl", "-fsS", "-X", method, f"http://127.0.0.1:{port}{path}"]
    if body:
        command += ["-H", "Content-Type: application/json", "-d", body]
    return json.loads(run_command(command).stdout)


def wait_qdrant(name: str, port: int) -> None:
    deadline = time.time() + 300
    while time.time() < deadline:
        if (
            run_command(
                ["curl", "-fsS", f"http://127.0.0.1:{port}/readyz"], check=False
            ).returncode
            == 0
        ):
            return
        time.sleep(2)
    raise AssertionError(f"{name}: Qdrant never became ready.\n{logs(name)}")


def test_bundled_qdrant_store_steps_from_1_17_to_1_20(built_image: str) -> None:
    with docker_volume("mem0-aio-qdrant-upgrade") as storage_volume:
        old = f"mem0-aio-qdrant-1-17-{uuid.uuid4().hex[:10]}"
        old_port = reserve_host_port()
        run_command(
            [
                "docker",
                "run",
                "-d",
                "--platform",
                "linux/amd64",
                "--name",
                old,
                "--entrypoint",
                "/usr/local/bin/qdrant",
                "-w",
                "/qdrant",
                "-p",
                f"{old_port}:6333",
                "-v",
                f"{storage_volume}:/mem0/storage",
                JUNE_IMAGE,
            ]
        )
        try:
            wait_qdrant(old, old_port)
            version = qdrant_json(old_port, "/")["version"]
            assert version.startswith("1.17."), version  # nosec B101
            qdrant_json(
                old_port,
                "/collections/aio_upgrade",
                "PUT",
                '{"vectors": {"size": 4, "distance": "Cosine"}}',
            )
            qdrant_json(
                old_port,
                "/collections/aio_upgrade/points?wait=true",
                "PUT",
                '{"points": [{"id": 1, "vector": [0.1, 0.2, 0.3, 0.4],'
                ' "payload": {"kept": "yes"}}]}',
            )
        finally:
            run_command(["docker", "rm", "-f", old], check=False)

        with container(storage_volume) as (name, ui_port, api_port, qdrant_port, _):
            wait_for_ready(name, ui_port, api_port, qdrant_port)
            version = qdrant_json(qdrant_port, "/")["version"]
            assert version.startswith("1.20."), version  # nosec B101
            point = qdrant_json(qdrant_port, "/collections/aio_upgrade/points/1")
            assert point["result"]["payload"] == {"kept": "yes"}  # nosec B101
            marker = run_command(
                ["docker", "exec", name, "cat", "/mem0/storage/.aio-qdrant-version"]
            ).stdout.strip()
            assert marker == "1.20"  # nosec B101
            assert "through 1.18" in logs(name)  # nosec B101
            assert "through 1.19" in logs(name)  # nosec B101
