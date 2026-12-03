"""Tests for ToolDefinition declarations, JSON Schema generation and dispatch."""

from __future__ import annotations

from appport_bridge import tools
from appport_bridge.tools import (
    PARAM_TYPES,
    TOOL_DEFINITIONS,
    get_tool_definition,
    get_tool_definitions,
    ok,
    run_tool,
    to_input_schema,
)

EXPECTED_TOOLS = {
    "list_windows",
    "inspect_window",
    "click_control",
    "set_text",
    "read_value",
    "press_key",
}


def test_every_definition_follows_v01_contract():
    assert {d["name"] for d in TOOL_DEFINITIONS} == EXPECTED_TOOLS
    for definition in TOOL_DEFINITIONS:
        assert set(definition) >= {"name", "description", "params", "returns"}
        # name 必须是 snake_case 且唯一
        assert definition["name"] == definition["name"].lower()
        assert " " not in definition["name"]
        assert isinstance(definition["description"], str)
        assert definition["description"].strip()
        assert definition["returns"]["type"] in {"str", "json"}
        assert isinstance(definition["returns"]["description"], str)
        for param in definition["params"]:
            assert set(param) >= {"name", "type", "description", "required", "default"}
            assert param["type"] in PARAM_TYPES
            assert isinstance(param["required"], bool)
            assert isinstance(param["description"], str) and param["description"].strip()


def test_names_are_unique():
    names = [d["name"] for d in TOOL_DEFINITIONS]
    assert len(names) == len(set(names))


def test_examples_only_use_declared_params():
    for definition in TOOL_DEFINITIONS:
        declared = {p["name"] for p in definition["params"]}
        for example in definition.get("examples", []):
            assert set(example) >= {"args", "result_hint"}
            assert set(example["args"]) <= declared, definition["name"]
            assert isinstance(example["result_hint"], str)


def test_schema_types_and_required():
    schema = to_input_schema(get_tool_definition("set_text"))
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["window", "text"]
    props = schema["properties"]
    assert props["window"]["type"] == "string"
    assert props["text"]["type"] == "string"
    assert props["index"]["type"] == "integer"
    assert props["mode"]["type"] == "string"
    assert props["mode"]["default"] == "auto"
    # 必填参数不应带 default 键
    assert "default" not in props["text"]


def test_schema_omits_required_when_no_params():
    schema = to_input_schema(get_tool_definition("list_windows"))
    assert schema["properties"] == {}
    assert "required" not in schema


def test_schema_bool_and_float_mapping():
    definition = {
        "name": "demo",
        "description": "d",
        "params": [
            {"name": "a", "type": "bool", "description": "d", "required": True, "default": None},
            {"name": "b", "type": "float", "description": "d", "required": False, "default": 1.5},
        ],
        "returns": {"type": "json", "description": "d"},
    }
    schema = to_input_schema(definition)
    assert schema["properties"]["a"]["type"] == "boolean"
    assert schema["properties"]["b"]["type"] == "number"
    assert schema["properties"]["b"]["default"] == 1.5


def test_schema_rejects_unknown_param_type():
    definition = {
        "name": "bad",
        "description": "d",
        "params": [
            {"name": "a", "type": "list", "description": "d", "required": True, "default": None}
        ],
        "returns": {"type": "json", "description": "d"},
    }
    try:
        to_input_schema(definition)
    except tools.ToolError as exc:
        assert exc.code == "INVALID_DEFINITION"
    else:  # pragma: no cover
        raise AssertionError("应当拒绝非法类型")


def test_get_tool_definitions_returns_a_copy():
    copy = get_tool_definitions()
    copy[0]["name"] = "hacked"
    copy[0]["params"].append({"name": "x"})
    assert TOOL_DEFINITIONS[0]["name"] == "list_windows"
    assert all(p["name"] != "x" for p in TOOL_DEFINITIONS[0]["params"])


def test_unknown_tool_returns_envelope():
    envelope = run_tool("nope", {})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "UNKNOWN_TOOL"


def test_unknown_argument_returns_envelope():
    envelope = run_tool("list_windows", {"bogus": 1})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_ARGUMENT"
    assert "bogus" in envelope["error"]["message"]


def test_missing_required_argument():
    envelope = run_tool("set_text", {"window": "x"})
    assert envelope["ok"] is False
    assert "text" in envelope["error"]["message"]


def test_wrong_type_argument():
    envelope = run_tool("inspect_window", {"window": "x", "max_depth": "deep"})
    assert envelope["ok"] is False
    assert "max_depth" in envelope["error"]["message"]


def test_int_accepts_integral_float(fake_config, fake_backend):
    from appport_bridge.uia import UiaClient

    client = UiaClient(fake_config, backend=fake_backend)
    envelope = run_tool(
        "inspect_window", {"window": "假记事本", "max_depth": 2.0}, client=client
    )
    # 2.0 应被接受为 2；不存在的窗口才报 WINDOW_NOT_FOUND
    assert envelope["ok"] is True
    assert envelope["data"]["max_depth"] == 2


def test_envelope_helpers():
    assert ok({"a": 1}) == {"ok": True, "data": {"a": 1}}
    assert tools.fail("X", "m") == {
        "ok": False,
        "error": {"code": "X", "message": "m"},
    }


def test_dispatch_passes_arguments_to_client(fake_config, fake_backend):
    from appport_bridge.uia import UiaClient

    client = UiaClient(fake_config, backend=fake_backend)
    envelope = run_tool("click_control", {"window": "假记事本", "name": "保存"}, client=client)
    assert envelope["ok"] is True
    assert envelope["data"]["method"] == "uia"
    assert [n.name for n in fake_backend.clicked] == ["保存"]


def test_dispatch_wraps_uia_error_as_envelope(fake_config, fake_backend):
    from appport_bridge.uia import UiaClient

    client = UiaClient(fake_config, backend=fake_backend)
    envelope = run_tool("click_control", {"window": "假记事本", "name": "没有这个"}, client=client)
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "CONTROL_NOT_FOUND"


def test_press_key_is_dispatchable_as_a_primitive(fake_config, fake_backend):
    """press_key 进到原语出口后必须能被 run_tool 正常调度。"""
    from appport_bridge.uia import UiaClient

    client = UiaClient(fake_config, backend=fake_backend)
    envelope = run_tool(
        "press_key", {"window": "假记事本", "keys": "enter", "repeat": 2}, client=client
    )
    assert envelope["ok"] is True
    assert envelope["data"]["normalized"] == "{ENTER}"
    assert envelope["data"]["repeat"] == 2
    assert fake_backend.keys_sent == ["{ENTER}", "{ENTER}"]


def test_press_key_requires_keys_argument():
    envelope = run_tool("press_key", {"window": "假记事本"})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_ARGUMENT"
    assert "keys" in envelope["error"]["message"]

