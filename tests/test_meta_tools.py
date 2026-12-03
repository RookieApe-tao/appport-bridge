"""meta 工具的离线测试：session 读取、固化、校验、回放，以及 MCP 侧录制。

这些测试不碰真机：session 与 adapter 都是临时文件，回放走 FakeBackend。
覆盖的是 A1（meta 工具进 MCP 出口）与 A2（--record-file）两条链路。
"""

from __future__ import annotations

import json


from appport_bridge import mcp_server
from appport_bridge.config import Config
from appport_bridge.meta_tools import (
    META_DEFINITIONS,
    SessionRecorder,
    call_meta_tool,
    is_meta_tool,
    read_session,
    solidify_from_session,
    validate_adapter,
)
from appport_bridge.recorder import Session
from appport_bridge.tools import TOOL_DEFINITIONS

from conftest import FakeBackend

NOTEPAD = "假记事本 - Notepad"


# -- 辅助 --------------------------------------------------------------------


def _step(index: int, action: str, args: dict, selector: dict | None = None) -> dict:
    return {
        "index": index,
        "action": action,
        "args": args,
        "selector": selector or {},
        "method": None,
        "located_by": "automation_id",
        "ok": True,
        "result": {"source": "rows"},
    }


def _write_session(path, *, steps=None, window=None) -> Session:
    session = Session.create(path, window=window or {
        "title": NOTEPAD,
        "pid": 4242,
        "class_name": "Notepad",
    })
    for step in steps or []:
        session.append(step)
    session.save()
    return session


def _two_step_session(tmp_path, name="s.json") -> str:
    path = tmp_path / name
    _write_session(
        path,
        steps=[
            _step(
                0,
                "set_text",
                {"window": NOTEPAD, "text": "hello", "automation_id": "SaveButton"},
                {
                    "automation_id": "SaveButton",
                    "control_type": "Edit",
                    "class_name": "Edit",
                    "path": [{"control_type": "Edit", "index": 0}],
                },
            ),
            _step(
                1,
                "read_value",
                {"window": NOTEPAD, "automation_id": "10020", "max_rows": 5},
                {
                    "automation_id": "10020",
                    "control_type": "List",
                    "class_name": "SysListView32",
                    "path": [{"control_type": "List", "index": 0}],
                },
            ),
        ],
    )
    return str(path)


# -- read_session ------------------------------------------------------------


def test_read_session_paginates(tmp_path):
    path = _two_step_session(tmp_path)
    first = read_session({"session_path": path, "limit": 1})
    assert first["ok"] is True
    data = first["data"]
    assert data["total_steps"] == 2
    assert data["offset"] == 0
    assert len(data["steps"]) == 1
    assert data["steps"][0]["action"] == "set_text"
    assert data["next_offset"] == 1

    second = read_session({"session_path": path, "offset": 1, "limit": 5})
    assert second["data"]["steps"][0]["action"] == "read_value"
    assert second["data"]["next_offset"] is None


def test_read_session_reports_missing_file(tmp_path):
    payload = read_session({"session_path": str(tmp_path / "nope.json")})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "SESSION_NOT_FOUND"


def test_read_session_rejects_bad_arguments(tmp_path):
    path = _two_step_session(tmp_path)
    assert read_session({})["error"]["code"] == "INVALID_ARGUMENT"
    assert read_session({"session_path": path, "limit": 0})["error"]["code"] == (
        "INVALID_ARGUMENT"
    )
    assert read_session({"session_path": path, "offset": "x"})["error"]["code"] == (
        "INVALID_ARGUMENT"
    )


def test_read_session_keeps_window_meta(tmp_path):
    path = _two_step_session(tmp_path)
    data = read_session({"session_path": path})["data"]
    assert data["window"]["title"] == NOTEPAD
    assert data["window"]["pid"] == 4242


# -- solidify_from_session ---------------------------------------------------


def test_solidify_from_session_returns_valid_yaml(tmp_path):
    path = _two_step_session(tmp_path)
    payload = solidify_from_session(
        {
            "session_path": path,
            "tool": "search_files",
            "adapter_name": "everything",
            "parametrize": "1=query,2=limit",
        }
    )
    assert payload["ok"] is True, payload
    data = payload["data"]
    assert "search_files" in data["yaml"]
    assert "{{ query }}" in data["yaml"] or "{{query}}" in data["yaml"]
    assert data["validate"]["ok"] is True
    adapter = data["validate"]["data"]["adapters"][0]
    assert adapter["adapter"] == "everything"
    assert adapter["tools"][0]["params"] == ["query", "limit"]


def test_solidify_from_session_self_validates(tmp_path):
    """生成的 YAML 必须当场过 parse + validate，不把半成品交给模型。"""
    path = _two_step_session(tmp_path)
    payload = solidify_from_session({"session_path": path, "tool": "search_files"})
    assert payload["ok"] is True
    assert payload["data"]["validate"]["ok"] is True
    assert payload["data"]["validate"]["data"]["warnings"] == []


def test_solidify_from_session_rejects_bad_parametrize(tmp_path):
    path = _two_step_session(tmp_path)
    payload = solidify_from_session(
        {"session_path": path, "tool": "search_files", "parametrize": "abc"}
    )
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_ARGUMENT"


def test_solidify_from_session_reports_missing_session(tmp_path):
    payload = solidify_from_session(
        {"session_path": str(tmp_path / "nope.json"), "tool": "x"}
    )
    assert payload["error"]["code"] == "SESSION_NOT_FOUND"


def test_solidify_from_session_requires_tool(tmp_path):
    path = _two_step_session(tmp_path)
    assert solidify_from_session({"session_path": path})["error"]["code"] == (
        "INVALID_ARGUMENT"
    )


# -- validate_adapter --------------------------------------------------------


def _yaml_from(tmp_path) -> str:
    payload = solidify_from_session(
        {"session_path": _two_step_session(tmp_path), "tool": "search_files"}
    )
    return payload["data"]["yaml"]


def test_validate_adapter_accepts_generated_yaml(tmp_path):
    payload = validate_adapter({"yaml_text": _yaml_from(tmp_path)})
    assert payload["ok"] is True
    assert payload["data"]["adapters"][0]["tools"][0]["steps"] == 2


def test_validate_adapter_rejects_broken_yaml():
    payload = validate_adapter({"yaml_text": "adapter: [unclosed"})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "ADAPTER_INVALID"


def test_validate_adapter_requires_text():
    assert validate_adapter({})["error"]["code"] == "INVALID_ARGUMENT"
    assert validate_adapter({"yaml_text": "   "})["error"]["code"] == "INVALID_ARGUMENT"


# -- run_adapter_tool / 录制 --------------------------------------------------


def _everything_adapter_text() -> str:
    return (
        "adapter:\n"
        "  name: everything\n"
        "  version: '1.0'\n"
        "  target:\n"
        "    window_title_contains: Notepad\n"
        "tools:\n"
        "  - name: search_files\n"
        "    description: 搜索文件\n"
        "    params:\n"
        "      - name: limit\n"
        "        type: int\n"
        "        description: 行数\n"
        "        required: false\n"
        "        default: 2\n"
        "    returns:\n"
        "      type: json\n"
        "      description: 结果\n"
        "    steps:\n"
        "      - action: read_value\n"
        "        locate:\n"
        "          control_type: Document\n"
        "        max_rows: '{{ limit }}'\n"
    )


def test_run_adapter_tool_uses_the_runner(fake_config):
    payload = call_meta_tool(
        "run_adapter_tool",
        {
            "yaml_text": _everything_adapter_text(),
            "tool": "search_files",
            "arguments_json": '{"limit": 1}',
        },
        client=None,
    )
    # 没有真机窗口（FakeBackend 未注入），应该是找不到窗口而不是崩掉。
    assert payload["ok"] is False
    assert "error" in payload


def test_run_adapter_tool_rejects_bad_json():
    payload = call_meta_tool(
        "run_adapter_tool",
        {
            "yaml_text": _everything_adapter_text(),
            "tool": "search_files",
            "arguments_json": "{not json",
        },
    )
    assert payload["error"]["code"] == "INVALID_ARGUMENT"


def test_call_meta_tool_unknown_name():
    assert call_meta_tool("nope", {})["error"]["code"] == "UNKNOWN_TOOL"


# -- SessionRecorder（--record-file） ----------------------------------------


class _RecordingFakeBackend(FakeBackend):
    """在 FakeBackend 上补 set_value/click 的既有行为即可，这里只用来断言行数。"""


def _fake_client(config):
    from appport_bridge.uia import UiaClient

    return UiaClient(config, backend=FakeBackend(config))


def test_session_recorder_appends_steps(tmp_path, fake_config):
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)

    envelope = recorder.call(
        "set_text",
        {"window": NOTEPAD, "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    assert envelope["ok"] is True
    assert envelope["data"]["recorded"]["step"] == 0
    assert recorder.steps == 1

    session = Session.load(tmp_path / "rec.json")
    assert len(session.steps) == 1
    assert session.steps[0]["action"] == "set_text"
    assert session.window["title"] == NOTEPAD


def test_session_recorder_skips_failed_actions(tmp_path, fake_config):
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)
    envelope = recorder.call(
        "set_text",
        {"window": "不存在的窗口", "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    assert envelope["ok"] is False
    assert recorder.steps == 0
    assert not (tmp_path / "rec.json").exists()


def test_session_recorder_surfaces_record_errors(tmp_path, fake_config, monkeypatch):
    """记账失败不能吞掉动作结果，只在 data.recorded_error 里说明。"""
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)

    def boom(*args, **kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr("appport_bridge.meta_tools.load_or_create_session", boom)
    envelope = recorder.call(
        "set_text",
        {"window": NOTEPAD, "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    assert envelope["ok"] is True
    assert "磁盘满了" in envelope["data"]["recorded_error"]


# -- MCP 出口 ----------------------------------------------------------------


def test_meta_tool_names_are_known():
    names = {definition["name"] for definition in META_DEFINITIONS}
    assert names == {
        "read_session",
        "solidify_from_session",
        "validate_adapter",
        "run_adapter_tool",
    }
    assert all(is_meta_tool(name) for name in names)
    assert not is_meta_tool("list_windows")


def test_default_surface_exposes_primitives_and_meta():
    surface = mcp_server.build_surface(Config())
    assert set(surface.names) == {d["name"] for d in TOOL_DEFINITIONS} | {
        d["name"] for d in META_DEFINITIONS
    }
    assert "meta 工具" in surface.describe()


def test_surface_dispatches_meta_tool(monkeypatch):
    captured = {}

    def fake_call(name, args, *, client=None, config=None):
        captured.update(name=name, args=dict(args))
        return {"ok": True, "data": {"echo": name}}

    monkeypatch.setattr(mcp_server, "call_meta_tool", fake_call)
    surface = mcp_server.build_surface(Config())
    payload = surface.call("read_session", {"session_path": "x.json"}, Config())
    assert payload == {"ok": True, "data": {"echo": "read_session"}}
    assert captured["name"] == "read_session"
    assert captured["args"] == {"session_path": "x.json"}


def test_surface_with_adapter_hides_meta_by_default():
    from appport_bridge.solidify import parse_adapter

    adapter = parse_adapter(
        {
            "adapter": {
                "name": "notepad",
                "version": "1.0",
                "target": {"window_title_contains": "Notepad"},
            },
            "tools": [
                {
                    "name": "write_note",
                    "description": "写",
                    "params": [],
                    "returns": {"type": "json", "description": "r"},
                    "steps": [{"action": "read_value", "locate": {"control_type": "Document"}}],
                }
            ],
        }
    )
    surface = mcp_server.build_surface(Config(), adapters=[adapter])
    assert surface.names == ["write_note"]


def test_surface_routes_primitives_through_recorder(monkeypatch, tmp_path):
    calls = []

    class FakeRecorder:
        path = tmp_path / "rec.json"

        def call(self, name, arguments, config):
            calls.append(name)
            return {"ok": True, "data": {"recorded": True}}

    surface = mcp_server.build_surface(Config(), recorder=FakeRecorder())
    payload = surface.call("list_windows", {}, Config())
    assert payload == {"ok": True, "data": {"recorded": True}}
    assert calls == ["list_windows"]
    assert "录制" in surface.describe()


def test_main_record_file_requires_primitives(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda config, surface=None: None)
    assert mcp_server.main(["--record-file", str(tmp_path / "r.json")]) == 2


def test_main_record_file_attaches_recorder(monkeypatch, tmp_path):
    recorded = {}
    monkeypatch.setattr(
        mcp_server,
        "serve_stdio",
        lambda config, surface=None: recorded.setdefault("surface", surface),
    )
    assert (
        mcp_server.main(
            ["--primitives", "--record-file", str(tmp_path / "r.json")]
        )
        == 0
    )
    assert recorded["surface"].recorder is not None
    assert "录制" in recorded["surface"].describe()


# -- 录制产物可直接固化 -------------------------------------------------------


def test_recorded_session_solidifies_into_runnable_adapter(tmp_path, fake_config):
    """A2 的闭环：原语调用被记账 → 固化 → 校验通过。"""
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)
    recorder.call(
        "set_text",
        {"window": NOTEPAD, "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    payload = solidify_from_session(
        {
            "session_path": str(tmp_path / "rec.json"),
            "tool": "write_note",
            "parametrize": "1=text",
        }
    )
    assert payload["ok"] is True, payload
    assert payload["data"]["validate"]["ok"] is True
    tools = payload["data"]["validate"]["data"]["adapters"][0]["tools"]
    assert tools[0]["params"] == ["text"]


def test_recorded_session_roundtrips_json(tmp_path, fake_config):
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)
    recorder.call(
        "set_text",
        {"window": NOTEPAD, "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    raw = json.loads((tmp_path / "rec.json").read_text(encoding="utf-8"))
    assert raw["schema"]
    assert len(raw["steps"]) == 1
    assert raw["steps"][0]["action"] == "set_text"


def test_recorded_session_skips_exploration_tools(tmp_path, fake_config):
    """list_windows / inspect_window 是探查，不进 adapter，也不占步骤序号。"""
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)
    recorder.call("list_windows", {}, fake_config)
    recorder.call(
        "set_text",
        {"window": NOTEPAD, "text": "hi", "automation_id": "SaveButton"},
        fake_config,
    )
    raw = json.loads((tmp_path / "rec.json").read_text(encoding="utf-8"))
    assert [step["action"] for step in raw["steps"]] == ["set_text"]
    # 只统计真正记账的步骤：探查动作既不进 session 也不计数。
    assert recorder.steps == 1


def test_recorded_click_tool_name_is_normalised(tmp_path, fake_config):
    """MCP 工具名 click_control 要记成 adapter 的动作名 click。"""
    recorder = SessionRecorder(tmp_path / "rec.json")
    recorder.client = _fake_client(fake_config)
    recorder.call(
        "click_control",
        {"window": NOTEPAD, "automation_id": "SaveButton"},
        fake_config,
    )
    raw = json.loads((tmp_path / "rec.json").read_text(encoding="utf-8"))
    assert raw["steps"][0]["action"] == "click"
