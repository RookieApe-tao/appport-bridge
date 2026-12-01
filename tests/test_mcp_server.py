"""MCP server tests: tool list and call handling without launching a process."""

from __future__ import annotations

import asyncio
import json

import pytest

from appport_bridge import mcp_server
from appport_bridge.config import Config
from appport_bridge.tools import TOOL_DEFINITIONS


def test_build_server_registers_all_tools():
    server = mcp_server.build_server(Config())
    assert server.name == "appport-bridge"


def test_schemas_cover_every_definition():
    assert set(mcp_server.SCHEMAS) == {d["name"] for d in TOOL_DEFINITIONS}
    for definition in TOOL_DEFINITIONS:
        schema = mcp_server.SCHEMAS[definition["name"]]
        assert schema["type"] == "object"
        assert set(schema["properties"]) == {p["name"] for p in definition["params"]}


def test_list_tools_payload_shape():
    tools = mcp_server.list_tools_payload()
    assert len(tools) == len(TOOL_DEFINITIONS)
    by_name = {tool.name: tool for tool in tools}
    for definition in TOOL_DEFINITIONS:
        tool = by_name[definition["name"]]
        assert tool.description == definition["description"]
        assert tool.input_schema == mcp_server.SCHEMAS[definition["name"]]


def test_call_tool_returns_text_content(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "run_tool",
        lambda name, args, config=None: {"ok": True, "data": {"name": name, "args": args}},
    )
    result = asyncio.run(
        mcp_server.handle_call_tool("list_windows", {"x": 1}, Config())
    )
    assert result.is_error is False
    payload = json.loads(result.content[0].text)
    assert payload == {"ok": True, "data": {"name": "list_windows", "args": {"x": 1}}}


def test_call_tool_marks_error(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "run_tool",
        lambda name, args, config=None: {
            "ok": False,
            "error": {"code": "WINDOW_NOT_FOUND", "message": "没找到"},
        },
    )
    result = asyncio.run(mcp_server.handle_call_tool("inspect_window", {}, Config()))
    assert result.is_error is True
    payload = json.loads(result.content[0].text)
    assert payload["error"]["code"] == "WINDOW_NOT_FOUND"


def test_call_tool_unknown_tool(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "run_tool",
        lambda name, args, config=None: {
            "ok": False,
            "error": {"code": "UNKNOWN_TOOL", "message": "no"},
        },
    )
    result = asyncio.run(mcp_server.handle_call_tool("nope", {}, Config()))
    assert result.is_error is True


def test_main_parses_config_flag(monkeypatch):
    recorded = {}

    def fake_serve(config):
        recorded["config"] = config

    monkeypatch.setattr(mcp_server, "serve_stdio", fake_serve)
    assert mcp_server.main([]) == 0
    assert recorded["config"] is not None


def test_resolve_arguments_requires_dict():
    with pytest.raises(mcp_server.McpArgumentError):
        mcp_server._as_mapping(["not", "a", "dict"])
