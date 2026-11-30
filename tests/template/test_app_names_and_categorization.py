from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess  # nosec B404
import sys
import types
from pathlib import Path

import pytest

from tests.conftest import API_SOURCE, REPO_ROOT

UPSTREAM_SOURCE_APP = (
    REPO_ROOT / "openmemory/openmemory/ui/components/shared/source-app.tsx"
)
OVERLAY_SOURCE_APP = REPO_ROOT / "docker/ui/source-app.tsx"
APP_KEY = re.compile(r"^  ([a-z][a-z0-9_]*): \{$", re.MULTILINE)


def _require_submodule() -> None:
    if not UPSTREAM_SOURCE_APP.exists() or not API_SOURCE.exists():
        pytest.fail(
            "Mem0 source submodule is missing. Run 'git submodule update --init --recursive'."
        )


def _known_apps(source: str) -> set[str]:
    block = source.split("= {", 1)[1].split("\n};\n", 1)[0]
    return set(APP_KEY.findall(block))


def test_overlay_is_upstream_source_app_plus_the_name_fallback() -> None:
    _require_submodule()
    upstream = UPSTREAM_SOURCE_APP.read_text()
    overlay = OVERLAY_SOURCE_APP.read_text()

    # Both directions: every app upstream knows keeps its entry, and the overlay adds none.
    assert _known_apps(overlay) == _known_apps(upstream)  # nosec B101
    assert "default" in _known_apps(overlay)  # nosec B101

    # Apart from the renamed map and the inserted fallback, the overlay is upstream's file,
    # so a submodule bump that changes this component fails here until the overlay follows.
    start = overlay.index('\ntype AppDisplay = (typeof knownApps)["default"];')
    end = overlay.index("}) as typeof knownApps & Record<string, AppDisplay>;\n")
    end += len("}) as typeof knownApps & Record<string, AppDisplay>;\n")
    restored = (overlay[:start] + overlay[end:]).replace(
        "const knownApps = {", "export const constants = {"
    )
    assert restored == upstream  # nosec B101


def test_overlay_keeps_unknown_app_names_instead_of_default() -> None:
    overlay = OVERLAY_SOURCE_APP.read_text()

    assert "export const constants = new Proxy(knownApps" in overlay  # nosec B101
    assert "name: displayName(prop)" in overlay  # nosec B101
    assert "startsWith(`${key}-`)" in overlay  # nosec B101
    assert "return target.default;" in overlay  # nosec B101


def test_dockerfile_builds_the_ui_with_the_overlay() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    source_copy = dockerfile.index("COPY openmemory/openmemory/ui/ ./")
    overlay_copy = dockerfile.index(
        "COPY docker/ui/source-app.tsx /build/ui/components/shared/source-app.tsx"
    )
    build = dockerfile.index("RUN pnpm build")

    assert source_copy < overlay_copy < build  # nosec B101


def test_ui_proxy_outlasts_a_slow_local_llm() -> None:
    next_config = (REPO_ROOT / "docker/next.config.mjs").read_text()
    timeout = re.search(r"proxyTimeout:\s*(\d+)", next_config)

    assert timeout is not None  # nosec B101
    assert int(timeout.group(1)) >= 300000  # nosec B101


@pytest.fixture
def patched_categorization(tmp_path: Path):
    """Apply the API patch to the pinned upstream source and return its categorization.py."""
    _require_submodule()
    if shutil.which("patch") is None:
        pytest.fail(
            "The 'patch' tool is required to apply docker/patches/openmemory-api.patch."
        )
    api = tmp_path / "api"
    shutil.copytree(API_SOURCE, api)
    with (REPO_ROOT / "docker/patches/openmemory-api.patch").open("rb") as patch_file:
        subprocess.run(  # nosec B603 B607
            ["patch", "-s", "-l", "-p2"], cwd=api, stdin=patch_file, check=True
        )
    return api / "app/utils/categorization.py"


def _load(path: Path, monkeypatch: pytest.MonkeyPatch, memory_client, openai_key: bool):
    """Import the patched module with its third-party and app imports stubbed out."""

    class BaseModel:
        def __init__(self, **fields):
            self.__dict__.update(fields)

        @classmethod
        def model_validate(cls, obj):
            if not isinstance(obj, dict) or not isinstance(obj.get("categories"), list):
                raise ValueError("categories missing")
            return cls(**obj)

    def retry(**_kwargs):
        return lambda function: function

    stubs = {
        "pydantic": types.SimpleNamespace(BaseModel=BaseModel),
        "dotenv": types.SimpleNamespace(load_dotenv=lambda: None),
        "openai": types.SimpleNamespace(
            OpenAI=lambda: pytest.fail("OpenAI must not be used")
        ),
        "tenacity": types.SimpleNamespace(
            retry=retry, stop_after_attempt=lambda n: n, wait_exponential=lambda **k: k
        ),
        "app.utils.prompts": types.SimpleNamespace(
            MEMORY_CATEGORIZATION_PROMPT="categorize"
        ),
    }
    memory_module = types.ModuleType("app.utils.memory")
    memory_module._memory_client = memory_client
    memory_module.get_memory_client = lambda: memory_client
    app_utils = types.ModuleType("app.utils")
    app_utils.memory = memory_module
    stubs.update(
        {
            "app": types.ModuleType("app"),
            "app.utils": app_utils,
            "app.utils.memory": memory_module,
        }
    )
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    for key in ("OPENAI_API_KEY", "OPENAI_ADMIN_KEY"):
        monkeypatch.delenv(key, raising=False)
    if openai_key:
        monkeypatch.setenv("OPENAI_API_KEY", "test")

    spec = importlib.util.spec_from_file_location("patched_categorization", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _LLM:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list[dict] = []

    def generate_response(self, messages, response_format=None):
        self.calls.append({"messages": messages, "response_format": response_format})
        return self.reply


def test_categories_come_from_the_configured_llm(
    patched_categorization: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _LLM(
        '<think>work it out</think>```json\n{"categories": ["Work", " Projects ", ""]}\n```'
    )
    module = _load(
        patched_categorization, monkeypatch, types.SimpleNamespace(llm=llm), False
    )

    categories = module.get_categories_for_memory("ship the release")
    assert categories == ["work", "projects"]  # nosec B101
    assert llm.calls[0]["response_format"] == {"type": "json_object"}  # nosec B101
    assert llm.calls[0]["messages"][1]["content"] == "ship the release"  # nosec B101


def test_no_llm_and_no_openai_key_skips_categorization(
    patched_categorization: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load(patched_categorization, monkeypatch, None, False)

    assert module.get_categories_for_memory("anything") == []  # nosec B101


def test_an_unreadable_reply_fails_instead_of_storing_nothing(
    patched_categorization: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _LLM("I would file this under work.")
    module = _load(
        patched_categorization, monkeypatch, types.SimpleNamespace(llm=llm), True
    )

    with pytest.raises(ValueError, match="no JSON object"):
        module.get_categories_for_memory("anything")


def test_stateless_mcp_route_answers_get_with_405() -> None:
    patcher = (REPO_ROOT / "docker/patches/openmemory-api.patch").read_text()

    assert '+    if request.method == "GET":' in patcher  # nosec B101
    answer = 'return Response(status_code=405, headers={"Allow": "POST, DELETE"})'
    assert f"+        {answer}" in patcher  # nosec B101
