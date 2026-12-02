"""录制器（capture 模式）的离线测试：session 读写、选择器快照、固化草稿。"""

from __future__ import annotations

import io
import json

import pytest
import yaml

from appport_bridge.recorder import (
    SESSION_SCHEMA,
    Session,
    SessionError,
    _strip_dynamic_text,
    _strip_typed_text,
    build_adapter_draft,
    capture_step,
    default_session_path,
    dump_adapter_yaml,
    execute_action,
    load_or_create_session,
    parse_interactive,
    record_executed_step,
    resolve_window_meta,
    run_interactive,
    selector_to_locate,
    snapshot_selector,
)
from appport_bridge.solidify import parse_adapter, validate_adapter


WINDOW = "假记事本 - Notepad"
PID = 4242


def _session(tmp_path, steps=None) -> Session:
    session = Session.create(
        tmp_path / "demo.json",
        window={"title": WINDOW, "pid": PID, "class_name": "Notepad"},
    )
    session.created_at = "2026-12-02T10:00:00+08:00"
    for step in steps or []:
        session.append(step)
    return session


def _click_step() -> dict:
    return {
        "action": "click",
        "args": {"window": WINDOW, "name": "保存"},
        "selector": {
            "automation_id": "SaveButton",
            "name": "保存",
            "control_type": "Button",
            "index": 0,
            "rect": {"left": 800, "top": 110, "width": 60, "height": 30},
        },
        "method": "uia",
        "located_by": "automation_id",
        "ok": True,
    }


# -- session 读写 ---------------------------------------------------------


def test_session_round_trip(tmp_path):
    session = _session(tmp_path)
    session.append({"action": "wait", "args": {"ms": 300}, "selector": {}})
    path = session.save()

    reloaded = Session.load(path)
    assert reloaded.schema == SESSION_SCHEMA
    assert reloaded.window["class_name"] == "Notepad"
    assert len(reloaded.steps) == 1
    assert reloaded.steps[0]["index"] == 0
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == SESSION_SCHEMA


def test_session_load_missing_file(tmp_path):
    with pytest.raises(SessionError) as excinfo:
        Session.load(tmp_path / "nope.json")
    assert excinfo.value.code == "SESSION_NOT_FOUND"


def test_session_load_rejects_unknown_schema(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": "appport-session/9", "steps": []}), encoding="utf-8")
    with pytest.raises(SessionError) as excinfo:
        Session.load(path)
    assert excinfo.value.code == "SESSION_SCHEMA"


def test_session_undo(tmp_path):
    session = _session(tmp_path, [_click_step()])
    removed = session.undo()
    assert removed and removed["action"] == "click"
    assert session.undo() is None


def test_load_or_create_appends_to_existing(tmp_path):
    path = tmp_path / "s.json"
    first = load_or_create_session(path, window={"title": WINDOW, "pid": PID})
    first.append(_click_step())
    first.save()

    second = load_or_create_session(path, window={"class_name": "Notepad"})
    assert second.window["class_name"] == "Notepad"
    assert second.window["title"] == WINDOW
    assert len(second.steps) == 1


# -- 选择器快照 -----------------------------------------------------------


def test_snapshot_selector_prefers_automation_id(client):
    selector = snapshot_selector(
        client,
        {"title": WINDOW, "pid": PID},
        control={
            "name": "保存",
            "automation_id": "SaveButton",
            "control_type": "Button",
            "rect": {"left": 800, "top": 110, "width": 60, "height": 30},
        },
        located_by="automation_id",
    )
    assert selector["automation_id"] == "SaveButton"
    assert selector["control_type"] == "Button"
    assert selector["path"][-1] == "Button[保存]"
    locate, warn = selector_to_locate(selector)
    # 级联：automation_id 档先试，同时带上更弱的 name 档与父链档做后备
    assert locate["automation_id"] == "SaveButton"
    assert locate["name"] == "保存"
    assert locate["control_type"] == "Button"
    assert locate["class_name"] == "Button"
    assert locate["path"], "父链档也要写进 locate，name 档失配时才能降级"
    assert warn is None


def test_snapshot_selector_without_control_keeps_located_by(client):
    selector = snapshot_selector(client, {"title": WINDOW}, control=None, located_by="window")
    assert selector["automation_id"] == ""
    assert selector["located_by"] == "window"
    locate, warn = selector_to_locate(selector)
    assert locate == {}
    assert warn and "fragile" in warn


def test_snapshot_selector_falls_back_when_window_gone(client, fake_backend):
    fake_backend.list_windows = lambda: []
    selector = snapshot_selector(
        client,
        {"title": "不存在的窗口"},
        control={"name": "保存", "control_type": "Button"},
    )
    assert selector["name"] == "保存"
    assert selector["path"] == []


def test_selector_to_locate_uses_name_and_control_type():
    locate, warn = selector_to_locate(
        {"name": "保存", "control_type": "Button", "index": 2}
    )
    assert locate == {"name": "保存", "control_type": "Button", "index": 2}
    assert warn is None


def test_selector_to_locate_empty_is_fragile():
    locate, warn = selector_to_locate({"name": "", "automation_id": ""})
    assert locate == {}
    assert warn and "fragile" in warn


# -- 执行 + 记录 ----------------------------------------------------------


def test_capture_step_records_selector(client, tmp_path):
    session = _session(tmp_path)
    step = capture_step(
        client, session, "click", {"window": WINDOW, "pid": PID, "name": "保存"}
    )
    assert step["index"] == 0
    assert step["action"] == "click"
    assert step["selector"]["automation_id"] == "SaveButton"
    assert step["method"] == "uia"
    assert session.steps[0] is step


def test_capture_step_wait_has_no_selector(client, tmp_path):
    session = _session(tmp_path)
    step = capture_step(client, session, "wait", {"window": WINDOW, "ms": 10})
    assert step["selector"]["name"] == ""
    assert step["result"] == {"waited_ms": 10}


def test_record_executed_step_does_not_execute(client, fake_backend, tmp_path):
    session = _session(tmp_path)
    step = record_executed_step(
        client,
        session,
        "set_text",
        {"window": WINDOW, "text": "hi", "control_type": "Document"},
        {"method": "value_pattern", "value": "hi", "control": {"control_type": "Document", "name": "文本编辑器"}},
    )
    assert step["method"] == "value_pattern"
    assert fake_backend.clicked == []
    assert len(session.steps) == 1


def test_record_executed_step_trims_huge_results(client, tmp_path):
    session = _session(tmp_path)
    step = record_executed_step(
        client,
        session,
        "inspect_window",
        {"window": WINDOW},
        {"windows": [{"title": "x" * 5000}]},
    )
    assert step["result"].get("_truncated") is True


def test_execute_action_rejects_unknown_action(client):
    with pytest.raises(SessionError) as excinfo:
        execute_action(client, "explode", {"window": WINDOW})
    assert excinfo.value.code == "SESSION_UNSUPPORTED_ACTION"


def test_resolve_window_meta_uses_real_window(client):
    meta = resolve_window_meta(client, "假记事本")
    assert meta["class_name"] == "Notepad"
    assert meta["title"] == WINDOW


def test_resolve_window_meta_respects_pid_filter(client):
    # FakeBackend 的窗口没有真实 pid，按 pid 过滤时匹配不到，退回原始标题
    meta = resolve_window_meta(client, "假记事本", pid=999)
    assert meta["class_name"] == ""


def test_resolve_window_meta_falls_back(client):
    meta = resolve_window_meta(client, "完全没这个窗口")
    assert meta["title"] == "完全没这个窗口"
    assert meta["class_name"] == ""


# -- 交互命令解析 ---------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "action", "expected"),
    [
        ("click --name 保存", "click", {"name": "保存"}),
        ("set-text 你好 世界", "set_text", {"text": "你好 世界"}),
        ("read-value", "read_value", {}),
        ("press-key ctrl+s", "press_key", {"keys": "ctrl+s"}),
        ("type-text 12+34=", "type_text", {"text": "12+34="}),
        ("wait 500", "wait", {"ms": 500}),
        ("inspect --max-depth 3", "inspect_window", {"max_depth": 3}),
        ("list-windows", "list_windows", {}),
        ("click --automation-id SaveButton --index=2", "click", {"automation_id": "SaveButton", "index": 2}),
    ],
)
def test_parse_interactive(line, action, expected):
    parsed_action, args = parse_interactive(line)
    assert parsed_action == action
    for key, value in expected.items():
        assert args[key] == value


def test_parse_interactive_unknown_command():
    with pytest.raises(SessionError) as excinfo:
        parse_interactive("teleport --x 1")
    assert excinfo.value.code == "SESSION_COMMAND"


def test_parse_interactive_bad_index():
    with pytest.raises(SessionError) as excinfo:
        parse_interactive("click --name a --index abc")
    assert excinfo.value.code == "SESSION_COMMAND"


def test_run_interactive_records_and_saves(client, tmp_path):
    session = _session(tmp_path)
    output: list[str] = []
    envelope = run_interactive(
        client,
        session,
        window=WINDOW,
        pid=PID,
        stdin=io.StringIO("click --name 保存\nwait 5\nundo\nquit\n"),
        echo=output.append,
    )
    assert envelope["ok"] is True
    assert envelope["data"]["steps"] == 1
    assert envelope["data"]["recorded_this_run"] == 2
    saved = json.loads(session.path.read_text(encoding="utf-8"))
    assert [step["action"] for step in saved["steps"]] == ["click"]
    assert any("已撤销" in line for line in output)


def test_run_interactive_reports_step_errors(client, tmp_path):
    session = _session(tmp_path)
    output: list[str] = []
    run_interactive(
        client,
        session,
        window=WINDOW,
        stdin=io.StringIO("click --name 根本没有\nquit\n"),
        echo=output.append,
    )
    assert session.steps == []
    assert any("CONTROL_NOT_FOUND" in line for line in output)


# -- 固化：session → adapter ---------------------------------------------


def test_build_adapter_draft_from_click_and_text(tmp_path):
    session = _session(
        tmp_path,
        [
            _click_step(),
            {
                "action": "set_text",
                "args": {"window": WINDOW, "text": "你好"},
                "selector": {
                    "automation_id": "",
                    "name": "文本编辑器",
                    "control_type": "Document",
                    "index": 0,
                },
            },
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="write_note", parametrize={1: "text"})
    assert doc["adapter"]["name"] == "write_note"
    assert doc["adapter"]["target"] == {"window_class": "Notepad"}
    tool = doc["tools"][0]
    assert tool["steps"][0]["action"] == "click"
    # 级联：稳的档位在前，弱的档位一并写进同一个 locate 供回放降级
    assert tool["steps"][0]["locate"] == {
        "automation_id": "SaveButton",
        "name": "保存",
        "control_type": "Button",
    }
    assert tool["steps"][1]["text"] == "{{text}}"
    assert tool["params"][0]["name"] == "text"
    assert warnings == []


def test_build_adapter_draft_wait_step_does_not_warn(tmp_path):
    # wait 步骤本来就没有选择器，不该触发 fragile 告警
    session = _session(
        tmp_path,
        [
            _click_step(),
            {"action": "wait", "args": {"window": WINDOW, "ms": 200}, "selector": {}},
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="poke_then_wait")
    assert doc["tools"][0]["steps"][1] == {"action": "wait", "ms": 200}
    assert warnings == []


def test_build_adapter_draft_wait_step_parametrized_writes_placeholder(tmp_path):
    # 参数化必须落到 step 上：只声明参数不写占位符，回放时等待时长仍写死，
    # 参数就成了摆设（这是修掉的既有 bug）。
    session = _session(
        tmp_path,
        [
            _click_step(),
            {"action": "wait", "args": {"window": WINDOW, "ms": 200}, "selector": {}},
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="poke_then_wait", parametrize={1: "pause"})
    tool = doc["tools"][0]
    assert tool["steps"][1] == {"action": "wait", "ms": "{{pause}}"}
    assert tool["params"] == [
        {
            "name": "pause",
            "type": "int",
            "description": "第 2 步等待的毫秒数",
            "required": True,
            "default": None,
        }
    ]
    assert warnings == []


def test_build_adapter_draft_wait_placeholder_dumps_and_validates(tmp_path):
    session = _session(
        tmp_path,
        [{"action": "wait", "args": {"window": WINDOW, "ms": 200}, "selector": {}}],
    )
    doc, _ = build_adapter_draft(session, tool="pause_a_bit", parametrize={0: "pause"})
    text = dump_adapter_yaml(doc)
    assert "ms: '{{pause}}'" in text or 'ms: "{{pause}}"' in text
    adapter = parse_adapter(yaml.safe_load(text))
    assert adapter.tool("pause_a_bit")["steps"][0]["ms"] == "{{pause}}"
    assert validate_adapter([adapter])["ok"] is True


def test_build_adapter_draft_skips_inspect_and_warns(tmp_path):
    session = _session(
        tmp_path,
        [
            {"action": "inspect_window", "args": {"window": WINDOW}, "selector": {}},
            _click_step(),
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="open_save")
    assert len(doc["tools"][0]["steps"]) == 1
    assert any("探查" in item for item in warnings)


def test_build_adapter_draft_fragile_click_uses_point(tmp_path):
    session = _session(
        tmp_path,
        [
            {
                "action": "click",
                "args": {"window": WINDOW},
                "selector": {
                    "name": "",
                    "automation_id": "",
                    "rect": {"left": 100, "top": 200, "width": 40, "height": 20},
                },
            }
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="poke")
    step = doc["tools"][0]["steps"][0]
    assert step["point"] == {"x": 120, "y": 210}
    assert step["_fragile"] is True
    assert warnings  # 提示 fragile

    text = dump_adapter_yaml(doc)
    assert "fragile" in text
    parsed = parse_adapter(yaml.safe_load(text))
    report = validate_adapter([parsed])
    assert report["ok"] is True


def test_build_adapter_draft_requires_window_hint(tmp_path):
    session = Session.create(tmp_path / "s.json")
    session.append(_click_step())
    with pytest.raises(SessionError):
        build_adapter_draft(session, tool="x")


def test_build_adapter_draft_empty_session(tmp_path):
    session = _session(tmp_path)
    with pytest.raises(SessionError) as excinfo:
        build_adapter_draft(session, tool="x")
    assert excinfo.value.code == "SESSION_EMPTY"


def test_dump_adapter_yaml_roundtrips_through_validate(tmp_path):
    session = _session(
        tmp_path,
        [
            _click_step(),
            {
                "action": "set_text",
                "args": {"window": WINDOW, "text": '带"引号" 和: 冒号'},
                "selector": {"name": "文本编辑器", "control_type": "Document", "index": 0},
            },
            {
                "action": "press_key",
                "args": {"window": WINDOW, "keys": "ctrl+s"},
                "selector": {},
            },
            {
                "action": "read_value",
                "args": {"window": WINDOW},
                "selector": {"name": "文本编辑器", "control_type": "Document"},
            },
        ],
    )
    doc, _ = build_adapter_draft(session, tool="save_note", parametrize={1: "text"})
    text = dump_adapter_yaml(doc)
    data = yaml.safe_load(text)
    adapter = parse_adapter(data)
    report = validate_adapter([adapter])
    assert report["ok"] is True
    assert report["data"]["adapters"][0]["tools"][0]["params"] == ["text"]
    assert adapter.tool("save_note")["steps"][1]["text"] == "{{text}}"


def test_build_adapter_draft_press_key_parametrized(tmp_path):
    session = _session(
        tmp_path,
        [
            {
                "action": "press_key",
                "args": {"window": WINDOW, "keys": "ctrl+s"},
                "selector": {},
            }
        ],
    )
    doc, _ = build_adapter_draft(session, tool="hit", parametrize={0: "chord"})
    params = doc["tools"][0]["params"]
    assert params[0]["name"] == "chord"
    assert params[0]["type"] == "str"
    assert doc["tools"][0]["steps"][0]["keys"] == "{{chord}}"


# -- copilot 修订项 -------------------------------------------------------


def test_selector_to_locate_cascades_all_tiers():
    """automation_id / name / 父链 三档要同时写进一个 locate，回放才能级联降级。"""
    locate, warn = selector_to_locate(
        {
            "automation_id": "SaveButton",
            "name": "保存",
            "control_type": "Button",
            "class_name": "Button",
            "index": 0,
            "path_levels": [
                {"control_type": "Pane", "index": 0},
                {"control_type": "Button", "index": 2},
            ],
        }
    )
    assert warn is None
    assert locate["automation_id"] == "SaveButton"
    assert locate["name"] == "保存"
    assert locate["control_type"] == "Button"
    assert locate["class_name"] == "Button"
    assert locate["path"] == [
        {"control_type": "Pane", "index": 0},
        {"control_type": "Button", "index": 2},
    ]


def test_selector_to_locate_keeps_single_level_path():
    """单层父链也有效（= 在窗口根下按 type+序号定位），不能因为是单层就丢掉。"""
    locate, _ = selector_to_locate(
        {"name": "", "automation_id": "", "path_levels": [{"control_type": "Document", "index": 0}]}
    )
    assert locate == {"path": [{"control_type": "Document", "index": 0}]}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("未命名 - 记事本", ""),
        ("无标题 - 记事本", ""),
        ("appport-demo.txt - 记事本", "appport-demo.txt"),
        ("保存", "保存"),
        ("", ""),
    ],
)
def test_strip_dynamic_text(raw, expected):
    assert _strip_dynamic_text(raw) == expected


def test_strip_typed_text_drops_name_matching_content():
    """编辑框的 name 等于当前内容时，name 档必然失配，必须丢弃。"""
    selector = {"name": "hello world", "control_type": "Document"}
    assert _strip_typed_text(selector, "hello world")["name"] == ""
    # 不相干的内容不动它
    assert _strip_typed_text(selector, "别的东西")["name"] == "hello world"


def test_record_executed_step_strips_typed_content_from_name(client, tmp_path):
    session = _session(tmp_path)
    step = record_executed_step(
        client,
        session,
        "set_text",
        {"window": WINDOW, "pid": PID, "text": "文本编辑器"},
        {"control": {"name": "文本编辑器", "control_type": "Document"}},
        max_depth=2,
    )
    assert step["selector"]["name"] == ""
    assert step["selector"]["name_stripped"] == "文本编辑器"


def test_record_executed_step_never_stores_password_text(client, tmp_path):
    """IsPassword=True 的控件：文本不落盘，结果抹成 <secret>。"""
    session = _session(tmp_path)
    step = record_executed_step(
        client,
        session,
        "set_text",
        {"window": WINDOW, "pid": PID, "name": "密码", "text": "hunter2"},
        {
            "control": {"name": "密码", "control_type": "Edit", "is_password": True},
            "value": "hunter2",
        },
        max_depth=2,
    )
    assert step["args"]["text"] == ""
    assert step["selector"]["secret"] is True
    assert "hunter2" not in json.dumps(step, ensure_ascii=False)


def test_build_adapter_draft_parametrises_secret_control(tmp_path):
    session = _session(
        tmp_path,
        [
            {
                "action": "set_text",
                "args": {"window": WINDOW, "text": ""},
                "selector": {"name": "密码", "control_type": "Edit", "secret": True},
            }
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="login")
    step = doc["tools"][0]["steps"][0]
    assert step["text"] == "{{secret_1}}"
    assert doc["tools"][0]["params"][0]["name"] == "secret_1"
    assert any("密码框" in line for line in warnings)


def test_build_adapter_draft_warns_about_unparameterised_values(tmp_path):
    session = _session(
        tmp_path,
        [
            {
                "action": "set_text",
                "args": {"window": WINDOW, "text": "写死的文本"},
                "selector": {"name": "文本编辑器", "control_type": "Document"},
            }
        ],
    )
    _doc, warnings = build_adapter_draft(session, tool="x")
    assert any("未被参数化" in line and "写死的文本" in line for line in warnings)


def test_build_adapter_draft_redact_defaults(tmp_path):
    session = _session(
        tmp_path,
        [
            {
                "action": "set_text",
                "args": {"window": WINDOW, "text": "私密内容"},
                "selector": {"name": "文本编辑器", "control_type": "Document"},
            }
        ],
    )
    doc, warnings = build_adapter_draft(session, tool="x", redact_defaults=True)
    assert doc["tools"][0]["steps"][0]["text"] == ""
    assert any("redact-defaults" in line for line in warnings)
    text = dump_adapter_yaml(doc)
    assert "私密内容" not in text


def test_default_session_dir_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("APPPORT_SESSION_DIR", str(tmp_path / "custom"))
    assert default_session_path("notepad") == tmp_path / "custom" / "notepad.json"


def test_dump_adapter_yaml_renders_path_block():
    doc = {
        "adapter": {"name": "x", "version": "1.0", "target": {"window_class": "Notepad"}},
        "tools": [
            {
                "name": "t",
                "description": "d",
                "params": [],
                "returns": {"type": "json", "description": "r"},
                "steps": [
                    {
                        "action": "click",
                        "locate": {
                            "name": "保存",
                            "control_type": "Button",
                            "path": [{"control_type": "Pane", "index": 0}],
                        },
                    }
                ],
            }
        ],
    }
    text = dump_adapter_yaml(doc)
    assert "path:" in text
    assert "{control_type: Pane, index: 0}" in text
    parsed = parse_adapter(yaml.safe_load(text))
    assert validate_adapter([parsed])["ok"] is True


# -- read_value：按行读取的行数（max_rows） ---------------------------------


def _read_value_step(max_rows) -> dict:
    return {
        "action": "read_value",
        "args": {"window": WINDOW, "name": "结果", "max_rows": max_rows},
        "selector": {
            "automation_id": "10020",
            "control_type": "List",
            "class_name": "SysListView32",
            "index": 0,
        },
        "method": "uia",
        "located_by": "automation_id",
        "ok": True,
    }


def test_build_adapter_draft_read_value_max_rows_literal(tmp_path):
    session = _session(tmp_path, [_read_value_step(5)])
    doc, _ = build_adapter_draft(session, tool="search")
    steps = doc["tools"][0]["steps"]
    assert [step["action"] for step in steps] == ["read_value"]
    assert steps[0]["max_rows"] == 5
    assert doc["tools"][0]["params"] == []


def test_build_adapter_draft_read_value_max_rows_parametrized(tmp_path):
    session = _session(tmp_path, [_read_value_step(5)])
    doc, _ = build_adapter_draft(session, tool="search", parametrize={0: "limit"})
    step = doc["tools"][0]["steps"][0]
    assert step["max_rows"] == "{{limit}}"
    param = doc["tools"][0]["params"][0]
    assert param["name"] == "limit"
    assert param["type"] == "int"
    assert param["required"] is False
    assert param["default"] == 5


def test_build_adapter_draft_read_value_without_max_rows_omits_field(tmp_path):
    session = _session(tmp_path, [_read_value_step(0)])
    doc, _ = build_adapter_draft(session, tool="search")
    assert "max_rows" not in doc["tools"][0]["steps"][0]


def test_dump_adapter_yaml_renders_max_rows(tmp_path):
    session = _session(tmp_path, [_read_value_step(3)])
    doc, _ = build_adapter_draft(session, tool="search")
    text = dump_adapter_yaml(doc)
    assert "max_rows: 3" in text
    adapter = parse_adapter(yaml.safe_load(text))
    assert validate_adapter([adapter])["ok"] is True
    assert adapter.tool("search")["steps"][0]["max_rows"] == 3


def test_dump_adapter_yaml_quotes_numeric_automation_id():
    """Everything 的 automation_id 是纯数字字符串，不加引号会被 YAML 读成 int。"""
    doc = {
        "adapter": {"name": "x", "version": "1.0", "target": {"window_class": "Notepad"}},
        "tools": [
            {
                "name": "t",
                "description": "d",
                "params": [],
                "returns": {"type": "json", "description": "r"},
                "steps": [
                    {
                        "action": "set_text",
                        "locate": {"automation_id": "10007", "control_type": "Edit"},
                        "text": "hi",
                    }
                ],
            }
        ],
    }
    text = dump_adapter_yaml(doc)
    assert 'automation_id: "10007"' in text
    parsed = yaml.safe_load(text)
    automation_id = parsed["tools"][0]["steps"][0]["locate"]["automation_id"]
    assert automation_id == "10007"
    assert isinstance(automation_id, str)


def test_parse_interactive_read_value_max_rows_is_int():
    action, args = parse_interactive("read_value --name 结果 --max_rows 7")
    assert action == "read_value"
    assert args["max_rows"] == 7


def test_parse_interactive_rejects_bad_max_rows():
    with pytest.raises(SessionError) as excinfo:
        parse_interactive("read_value --max_rows 七")
    assert "--max_rows 需要整数" in str(excinfo.value)
