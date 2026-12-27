"""What the server costs in the model's context, and that nothing important is cut off.

Claude Code shows the model at most 4,096 characters (2,048 before 2.1.296) of the server's
instructions and of a tool description; the rest disappears silently.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.guide import DESCRIPTION_LIMIT, INSTRUCTIONS, INSTRUCTIONS_LIMIT, TOPICS, guide_index
from flipper_zero_mcp.server import create_server
from flipper_zero_mcp.toolsets import CORE, TOOLS, TOOLSETS, ToolPolicy

#: Size of the whole tools/list (characters of JSON) and of the tools loaded from the start.
#: It was 72.9 KB before the descriptions were cut. Raise these only for a new tool.
TOTAL_BUDGET = 64_000
CORE_BUDGET = 13_000


async def _tools(policy: ToolPolicy | None = None) -> dict[str, Any]:
    async with Client(create_server(policy=policy or ToolPolicy())) as client:
        return {
            t.name: _without_titles(t.model_dump(by_alias=True, exclude_none=True))
            for t in (await client.list_tools()).tools
        }


def _without_titles(schema: Any) -> Any:
    """mcp before 2.4 (the newest for Python 3.10) repeats every parameter's name as its "title"."""
    if isinstance(schema, dict):
        return {k: _without_titles(v) for k, v in schema.items() if not (k == "title" and isinstance(v, str))}
    return [_without_titles(v) for v in schema] if isinstance(schema, list) else schema


def test_instructions_survive_every_known_limit() -> None:
    assert len(INSTRUCTIONS) <= INSTRUCTIONS_LIMIT == 2048
    # What must never be missed comes first.
    head = INSTRUCTIONS[:1000]
    assert "confirm=true" in head and "Ask first" in head and "whole batch" in head and '"Send" softkey' in head and "Infrared" in head


def test_policy_notes_still_fit_the_limit() -> None:
    policy = ToolPolicy(frozenset(set(TOOLSETS) - {"gpio"}), read_only=True, no_tx=True)
    server = create_server(policy=policy)
    assert "read-only" in (server.instructions or "")
    assert len(server.instructions or "") <= INSTRUCTIONS_LIMIT


@pytest.mark.anyio
async def test_tool_descriptions_and_total_size() -> None:
    tools = await _tools()
    assert {n for n, t in tools.items() if len(t["description"]) > DESCRIPTION_LIMIT} == set()
    assert sum(len(json.dumps(t)) for t in tools.values()) <= TOTAL_BUDGET
    assert sum(len(json.dumps(t)) for n, t in tools.items() if n in CORE) <= CORE_BUDGET


@pytest.mark.anyio
async def test_every_tool_can_be_found_and_the_core_is_loaded_upfront() -> None:
    tools = await _tools()
    assert set(tools) == set(TOOLS)
    for name, tool in tools.items():
        meta = tool["_meta"]
        assert meta["anthropic/searchHint"] == TOOLS[name].hint
        assert meta.get("anthropic/alwaysLoad", False) is (name in CORE)
    assert {"screen_capture", "press_button", "navigate", "app_start", "flipper_guide"} <= CORE
    assert {info.toolset for info in TOOLS.values()} == set(TOOLSETS)


@pytest.mark.anyio
async def test_guide_topics_tool_and_resources_agree() -> None:
    async with Client(create_server()) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        topics = tools["flipper_guide"].input_schema["properties"]["topic"]["enum"]
        assert set(topics) == {"index", *TOPICS}
        resources = {str(r.uri) for r in (await client.list_resources()).resources}
        assert resources == {f"flipper://guide/{t}" for t in TOPICS}
        for topic in TOPICS:
            result = await client.call_tool("flipper_guide", {"topic": topic})
            assert result.content[0].text == TOPICS[topic].text  # type: ignore[union-attr]
            read = await client.read_resource(f"flipper://guide/{topic}")
            assert read.contents[0].text == TOPICS[topic].text  # type: ignore[union-attr]
        index = await client.call_tool("flipper_guide", {})
        assert index.content[0].text == guide_index()  # type: ignore[union-attr]
    for topic in TOPICS:
        assert re.search(rf"\b{topic}\b", INSTRUCTIONS), f"the instructions do not name the topic {topic}"


@pytest.mark.anyio
async def test_guide_names_only_tools_that_exist() -> None:
    known = set(TOOLS)
    families = ("storage_", "app_", "gpio_", "flipper_", "subghz_", "screen_")
    for text in (INSTRUCTIONS, *(t.text for t in TOPICS.values())):
        for word in re.findall(r"\b[a-z]+(?:_[a-z0-9]+)+\b(?!\*)", text):
            if word.startswith(families) and word + "_" not in text:
                assert word in known, word


@pytest.mark.anyio
async def test_read_only_and_toolset_policies() -> None:
    read_only = await _tools(ToolPolicy(read_only=True))
    assert {"screen_capture", "storage_list", "flipper_connect"} <= set(read_only)
    assert not {"press_button", "navigate", "cli_run", "storage_write", "app_start", "subghz_tx_file"} & set(read_only)
    few = await _tools(ToolPolicy(frozenset({"core", "files"})))
    assert {TOOLS[n].toolset for n in few} == {"core", "files"}


def test_policy_from_env(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    for name in ("FLIPPER_ZERO_TOOLSETS", "FLIPPER_ZERO_READ_ONLY", "FLIPPER_ZERO_NO_TX"):
        monkeypatch.delenv(name, raising=False)
    assert ToolPolicy.from_env() == ToolPolicy()
    monkeypatch.setenv("FLIPPER_ZERO_TOOLSETS", "files, Radio")
    monkeypatch.setenv("FLIPPER_ZERO_READ_ONLY", "1")
    assert ToolPolicy.from_env() == ToolPolicy(frozenset({"core", "files", "radio"}), read_only=True)
    monkeypatch.setenv("FLIPPER_ZERO_TOOLSETS", "flies")
    assert ToolPolicy.from_env().toolsets == frozenset(TOOLSETS)  # a typo must not remove every tool
    assert "flies" in caplog.text



def test_guide_pages_have_a_title_and_a_summary() -> None:
    assert all(t.summary and t.text.startswith("# ") for t in TOPICS.values())
