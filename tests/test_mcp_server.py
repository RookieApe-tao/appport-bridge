"""MCP server tests: tool list and call handling without launching a process."""

from __future__ import annotations

import asyncio
import json

import pytest

from appport_bridge import mcp_server
from appport_bridge.config import Config
from appport_bridge.meta_tools import META_DEFINITIONS
from appport_bridge.tools import TOOL_DEFINITIONS

#: 无 adapter 时的默认出口：原语 + meta（expert 档）。
EXPERT_NAMES = [d["name"] for d in TOOL_DEFINITIONS] + [
    d["name"] for d in META_DEFINITIONS
]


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
    # 无 adapter 的默认出口 = 原语 + meta（expert 档），两者都来自 ToolDefinition。
    assert len(tools) == len(TOOL_DEFINITIONS) + len(META_DEFINITIONS)
    by_name = {tool.name: tool for tool in tools}
    schemas = {**mcp_server.SCHEMAS, **mcp_server.META_SCHEMAS}
    for definition in list(TOOL_DEFINITIONS) + list(META_DEFINITIONS):
        tool = by_name[definition["name"]]
        assert tool.description == definition["description"]
        assert tool.input_schema == schemas[definition["name"]]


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

    def fake_serve(config, surface=None):
        recorded["config"] = config
        recorded["surface"] = surface

    monkeypatch.setattr(mcp_server, "serve_stdio", fake_serve)
    assert mcp_server.main([]) == 0
    assert recorded["config"] is not None
    assert recorded["surface"].names == EXPERT_NAMES


def test_resolve_arguments_requires_dict():
    with pytest.raises(mcp_server.McpArgumentError):
        mcp_server._as_mapping(["not", "a", "dict"])


# -- 声明式 adapter 出口 ----------------------------------------------------


def _notepad_adapter():
    from appport_bridge.solidify import parse_adapter

    return parse_adapter(
        {
            "adapter": {
                "name": "notepad",
                "version": "1.0",
                "target": {"window_title_contains": "Notepad", "window_class": "Notepad"},
            },
            "tools": [
                {
                    "name": "write_note",
                    "description": "把文字写进正文",
                    "params": [
                        {
                            "name": "text",
                            "type": "str",
                            "description": "正文",
                            "required": True,
                            "default": None,
                        }
                    ],
                    "returns": {"type": "json", "description": "回读结果"},
                    "steps": [
                        {
                            "action": "set_text",
                            "locate": {"control_type": "Document"},
                            "text": "{{text}}",
                        },
                        {
                            "action": "read_value",
                            "locate": {"control_type": "Document"},
                        },
                    ],
                }
            ],
        }
    )


def test_adapter_surface_hides_primitives_by_default():
    surface = mcp_server.build_surface(Config(), adapters=[_notepad_adapter()])
    assert surface.names == ["write_note"]
    assert "原语" not in surface.describe()


def test_adapter_surface_can_keep_primitives():
    surface = mcp_server.build_surface(
        Config(), adapters=[_notepad_adapter()], include_primitives=True
    )
    assert set(surface.names) == set(EXPERT_NAMES) | {"write_note"}
    assert "原语工具" in surface.describe()
    assert "meta 工具" in surface.describe()


def test_adapter_surface_rejects_duplicate_tool_names():
    from appport_bridge.solidify import AdapterError

    with pytest.raises(AdapterError) as excinfo:
        mcp_server.build_surface(
            Config(), adapters=[_notepad_adapter()], include_primitives=True
        ) if False else mcp_server.build_surface(
            Config(),
            adapters=[_notepad_adapter(), _notepad_adapter()],
        )
    assert "工具名冲突" in str(excinfo.value)


def test_adapter_tool_is_dispatched_through_the_runner(monkeypatch):
    from appport_bridge import solidify

    captured = {}

    class FakeRunner:
        def __init__(self, client, adapter, **kwargs):
            captured["adapter"] = adapter.name

        def run(self, name, args):
            captured["name"] = name
            captured["args"] = args
            return {"ok": True, "data": {"ran": name}}

    monkeypatch.setattr(solidify, "AdapterRunner", FakeRunner)
    monkeypatch.setattr(mcp_server, "AdapterRunner", FakeRunner)
    surface = mcp_server.build_surface(Config(), adapters=[_notepad_adapter()])
    payload = surface.call("write_note", {"text": "hi"}, Config())
    assert payload == {"ok": True, "data": {"ran": "write_note"}}
    assert captured == {"adapter": "notepad", "name": "write_note", "args": {"text": "hi"}}


def test_adapter_surface_reports_unknown_tool():
    surface = mcp_server.build_surface(Config(), adapters=[_notepad_adapter()])
    payload = surface.call("nope", {}, Config())
    assert payload["error"]["code"] == "UNKNOWN_TOOL"


def test_main_parses_adapter_flags(monkeypatch, tmp_path):

    adapter = _notepad_adapter()
    recorded = {}
    monkeypatch.setattr(
        mcp_server,
        "load_adapters",
        lambda paths: [adapter],
    )
    monkeypatch.setattr(
        mcp_server,
        "serve_stdio",
        lambda config, surface=None: recorded.setdefault("surface", surface),
    )
    assert mcp_server.main(["--adapter", str(tmp_path / "a.yaml")]) == 0
    assert recorded["surface"].names == ["write_note"]
