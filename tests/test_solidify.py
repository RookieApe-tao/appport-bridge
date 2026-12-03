"""Adapter（声明式固化层）测试：解析、校验、投影与步骤执行，全部离线。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from appport_bridge.solidify import (
    ACTIONS,
    AdapterError,
    AdapterRunner,
    AdapterTarget,
    adapter_tool_definitions,
    load_adapter,
    load_adapters,
    parse_adapter,
    validate_adapter,
)
from appport_bridge.uia import UiaClient
from conftest import FakeBackend, FakeWindowHandle

MINIMAL = {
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
                {"action": "set_text", "locate": {"control_type": "Document"}, "text": "{{text}}"},
                {"action": "read_value", "locate": {"control_type": "Document"}, "as": "readback"},
            ],
        }
    ],
}


def _adapter(**overrides):
    data = json.loads(json.dumps(MINIMAL))
    for key, value in overrides.items():
        data["adapter"][key] = value
    return data


# -- 解析与校验 ------------------------------------------------------------


def test_parse_minimal_adapter():
    adapter = parse_adapter(MINIMAL, source="inline")
    assert adapter.name == "notepad"
    assert adapter.target == AdapterTarget("Notepad", "Notepad", None)
    assert adapter.tool_names() == ["write_note"]
    assert adapter.source == "inline"


def test_adapter_name_must_be_snake_case():
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(_adapter(name="Notepad-2"))
    assert "snake_case" in str(excinfo.value)


def test_target_cannot_be_empty():
    data = json.loads(json.dumps(MINIMAL))
    data["adapter"]["target"] = {}
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert excinfo.value.code == "ADAPTER_INVALID"


def test_tools_must_be_non_empty():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"] = []
    with pytest.raises(AdapterError):
        parse_adapter(data)


@pytest.mark.parametrize(
    "mutation, needle",
    [
        (lambda t: t.update(action="fly"), "action 不支持"),
        (lambda t: t.update(locate={"nope": 1}), "locate 含未知字段"),
        (lambda t: t.pop("text"), "set_text 需要 text 字段"),
    ],
)
def test_invalid_step_is_rejected(mutation, needle):
    data = json.loads(json.dumps(MINIMAL))
    mutation(data["tools"][0]["steps"][0])
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert needle in str(excinfo.value)


def test_type_text_step_requires_text():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][1] = {"action": "type_text"}
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert "type_text 需要 text 字段" in str(excinfo.value)


def test_placeholder_must_reference_declared_param():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][0]["text"] = "{{missing}}"
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert "未定义的占位符" in str(excinfo.value)


def test_placeholder_may_reference_previous_binding():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"].append(
        {"action": "read_value", "locate": {"name": "{{readback.control.name}}"}}
    )
    adapter = parse_adapter(data)
    assert adapter.tool_names() == ["write_note"]


def test_param_default_must_match_type():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["params"][0]["default"] = 3
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert "default" in str(excinfo.value)


def test_unknown_adapter_extension(tmp_path: Path):
    path = tmp_path / "adapter.ini"
    path.write_text("x=1", encoding="utf-8")
    with pytest.raises(AdapterError) as excinfo:
        load_adapter(path)
    assert excinfo.value.code == "ADAPTER_UNSUPPORTED_FORMAT"


def test_load_adapters_rejects_duplicate_names(tmp_path: Path):
    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    payload = json.dumps(MINIMAL)
    first.write_text(payload, encoding="utf-8")
    second.write_text(payload, encoding="utf-8")
    with pytest.raises(AdapterError) as excinfo:
        load_adapters([first, second])
    assert "重复" in str(excinfo.value)


def test_shipped_adapters_are_valid():
    root = Path(__file__).resolve().parent.parent / "adapters"
    adapters = load_adapters(
        [root / "notepad.yaml", root / "calculator.yaml"]
    )
    report = validate_adapter(adapters)
    assert report["ok"] is True
    names = {item["adapter"] for item in report["data"]["adapters"]}
    assert names == {"notepad", "calculator"}


EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "adapters"


def test_shipped_examples_are_valid():
    """examples/ 下随仓库发布的 adapter 也要能过校验（不只是 adapters/）。"""
    paths = sorted(EXAMPLES.glob("*.yaml"))
    assert paths, "examples/adapters 里应该有示例"
    report = validate_adapter(load_adapters(paths))
    assert report["ok"] is True, report


def test_sevenzip_adapter_does_not_click_the_dropdown():
    """回归：7-Zip 的「打开」按钮是地址栏 ComboBox 的下拉箭头，点它不会导航。

    这个坑的可怕之处在于它**不会报错**：点了下拉箭头，7-Zip 只是展开历史
    列表、停在原地，第 3 步照样读得到「当前目录」的行，于是 ``ok: true``
    掩盖了「根本没去目标目录」。验收就是这么抓到的——同一份 adapter 传
    ``path=C:\\Users`` 却返回了 ``C:\\Windows\\System32`` 的内容。

    真正能导航的是在地址栏里敲回车，那是 ``press_key`` 动作。这里把
    「不许点 DropDown」钉成测试：以后谁把这一步改回去、或者从录制结果
    重新生成 YAML 时把 auto_id 换回 DropDown，立刻红。
    """
    adapter = load_adapter(EXAMPLES / "sevenzip-list.yaml")
    tool = adapter.tool("list_files")
    steps = tool["steps"]

    # 1) 没有任何一步点击 automation_id=DropDown 的按钮。
    for step in steps:
        locate = step.get("locate") or {}
        if step["action"] in {"click", "click_control"}:
            assert str(locate.get("automation_id") or "") != "DropDown", (
                "7-Zip 的 DropDown 是地址栏下拉箭头，点它不会导航；"
                "请改用 press_key 回车"
            )

    # 2) 导航靠的是「写地址栏 → 回车」这一对，且回车落在地址栏那个 Edit 上。
    actions = [step["action"] for step in steps]
    assert "press_key" in actions, "7-Zip 的目录导航依赖 press_key 回车"
    key_step = next(s for s in steps if s["action"] == "press_key")
    assert key_step["keys"].strip().lower() in {"enter", "return"}
    assert str(key_step["locate"].get("automation_id") or "") == "1003"
    assert str(key_step["locate"].get("control_type") or "").lower() == "edit"

    # 3) 顺序必须是 写 → 回车 → 读，否则回车之后马上读会读到上一个目录。
    assert actions.index("press_key") == actions.index("set_text") + 1
    assert actions.index("read_value") == actions.index("press_key") + 1


def test_sevenzip_adapter_navigates_in_a_fake_scenario(fake_config):
    """把「点下拉箭头不导航、回车才导航」做成 fake 场景，验证 adapter 自身写对。

    假的 7-Zip：地址栏 Edit（automation_id=1003）接 set_value 写值；DropDown
    按钮（automation_id=DropDown）被点击时**什么都不做**（这正是真实行为，
    也是当初那个静默 bug 的来源）；``press_key("{ENTER}")`` 才把窗口标题和
    文件列表切到地址栏里的目录。
    """
    from appport_bridge.uia import ControlNode, Rect, UiaClient

    ZIP_PID = 8888
    FOLDERS = {
        "C:\\": ["$Recycle.Bin", "Windows"],
        "C:\\Windows": [".soft", "appcompat"],
        "C:\\Program Files\\7-Zip": ["Lang", "7-zip.chm"],
    }

    class FakeSevenZip(FakeBackend):
        def __init__(self, config) -> None:
            super().__init__(config)
            self.title = "C:\\"
            self.address = ""

        def list_windows(self):
            self.list_windows_calls += 1
            return [
                ControlNode(
                    control_type="Window",
                    name=self.title,
                    class_name="7-Zip::FM",
                    rect=Rect(0, 0, 1000, 800),
                    handle=FakeWindowHandle("fake-7z", ZIP_PID),
                )
            ]

        def load_children(self, node, *, max_depth: int, max_children: int = 0) -> None:
            self.load_calls.append((node.name, max_depth, max_children))
            if max_depth <= 0 or node.class_name != "7-Zip::FM":
                return
            address = ControlNode(
                control_type="Edit",
                name="",
                automation_id="1003",
                class_name="Edit",
                rect=Rect(10, 10, 400, 40),
                handle="fake-address",
            )
            dropdown = ControlNode(
                control_type="Button",
                name="打开",
                automation_id="DropDown",
                class_name="Button",
                rect=Rect(405, 10, 424, 37),
                handle="fake-dropdown",
            )
            rows = [
                ControlNode(
                    control_type="ListItem",
                    name=name,
                    rect=Rect(0, 100 + i * 20, 1000, 120 + i * 20),
                    handle=f"row-{i}",
                    children=[
                        ControlNode(
                            control_type="Text",
                            name=name,
                            rect=Rect(5, 100 + i * 20, 400, 120 + i * 20),
                            handle=f"cell-{i}",
                        )
                    ],
                )
                for i, name in enumerate(FOLDERS.get(self.title, []))
            ]
            listing = ControlNode(
                control_type="List",
                name="",
                automation_id="1001",
                class_name="SysListView32",
                rect=Rect(0, 90, 1000, 780),
                handle="fake-list",
                children=rows,
            )
            node.children = [address, dropdown, listing]

        def set_value(self, node, text: str) -> bool:
            if node.automation_id == "1003":
                self.address = text
                return True
            return super().set_value(node, text)

        def send_keys(self, node, keys: str) -> None:
            self.keys_sent.append(keys)
            if keys == "{ENTER}" and node.automation_id == "1003":
                self.title = self.address.rstrip("\\") or self.address

    backend = FakeSevenZip(fake_config)
    client = UiaClient(fake_config, backend=backend)
    runner = AdapterRunner(
        client, load_adapter(EXAMPLES / "sevenzip-list.yaml"), sleep=lambda _s: None
    )

    envelope = runner.run("list_files", {"path": "C:\\Program Files\\7-Zip", "limit": 3})

    assert envelope["ok"] is True, envelope
    result = envelope["data"]["result"]
    assert result["window"] == "C:\\Program Files\\7-Zip"
    assert [row[0] for row in result["rows"]] == ["Lang", "7-zip.chm"]
    # 关键：真正按下的是回车，而且没有被下拉箭头骗过去。
    assert backend.keys_sent == ["{ENTER}"]
    assert all(s.automation_id != "DropDown" for s in backend.clicked)


# -- 投影 ------------------------------------------------------------------


def test_tool_definitions_are_tooldefinition_v01():
    definition = adapter_tool_definitions(parse_adapter(MINIMAL))[0]
    assert set(definition) <= {
        "name",
        "description",
        "params",
        "returns",
        "examples",
    }
    assert definition["params"][0]["name"] == "text"
    assert "steps" not in definition


# -- 执行 ------------------------------------------------------------------


def test_run_executes_steps_and_returns_envelope(client: UiaClient):
    adapter = parse_adapter(MINIMAL)
    runner = AdapterRunner(client, adapter, sleep=lambda _s: None)

    envelope = runner.run("write_note", {"text": "hello"})

    assert envelope["ok"] is True
    data = envelope["data"]
    assert data["adapter"] == "notepad"
    assert data["tool"] == "write_note"
    assert [step["action"] for step in data["steps"]] == ["set_text", "read_value"]
    assert all(step["ok"] for step in data["steps"])
    assert data["result"]["value"] == "hello"
    assert data["window"]["class_name"] == "Notepad"


def test_run_rejects_missing_required_param(client: UiaClient):
    runner = AdapterRunner(client, parse_adapter(MINIMAL))
    envelope = runner.run("write_note", {})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "INVALID_ARGUMENT"


def test_run_unknown_tool(client: UiaClient):
    runner = AdapterRunner(client, parse_adapter(MINIMAL))
    envelope = runner.run("nope", {})
    assert envelope["error"]["code"] == "UNKNOWN_TOOL"


def test_window_not_found_is_reported(client: UiaClient):
    data = json.loads(json.dumps(MINIMAL))
    data["adapter"]["target"] = {"window_title_contains": "不存在的窗口"}
    runner = AdapterRunner(client, parse_adapter(data))
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "WINDOW_NOT_FOUND"


def test_expect_mismatch_fails_the_run(client: UiaClient):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][1]["expect"] = {"value": "别的内容"}
    runner = AdapterRunner(
        client, parse_adapter(data), sleep=lambda _s: None
    )
    envelope = runner.run("write_note", {"text": "hello"})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "ADAPTER_EXPECT"
    assert "第 2 步校验失败" in envelope["error"]["message"]


def test_expect_value_uses_containment(client: UiaClient):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][1]["expect"] = {"value": "{{text}}"}
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "hi"})
    assert envelope["ok"] is True


def test_window_override_narrows_to_pid(client: UiaClient):
    adapter = parse_adapter(MINIMAL)
    runner = AdapterRunner(
        client, adapter, sleep=lambda _s: None, window_override={"pid": 4321}
    )
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "WINDOW_NOT_FOUND"


def test_wait_step_is_recorded(client: UiaClient):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"].insert(0, {"action": "wait", "ms": 5})
    slept: list[float] = []
    runner = AdapterRunner(client, parse_adapter(data), sleep=slept.append)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is True
    assert slept == [0.005]
    assert envelope["data"]["steps"][0]["action"] == "wait"


def test_wait_ms_accepts_placeholder_and_replays_substituted_value(client: UiaClient):
    """{{pause}} 必须真的换成调用方给的整数毫秒，而不是当字面量 sleep。"""
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["params"].append(
        {"name": "pause", "type": "int", "description": "停顿", "required": True, "default": None}
    )
    data["tools"][0]["steps"].insert(0, {"action": "wait", "ms": "{{pause}}"})
    slept: list[float] = []
    runner = AdapterRunner(client, parse_adapter(data), sleep=slept.append)
    envelope = runner.run("write_note", {"text": "x", "pause": 120})
    assert envelope["ok"] is True
    assert slept == [0.12]
    assert envelope["data"]["steps"][0]["action"] == "wait"


@pytest.mark.parametrize(
    ("ms", "needle"),
    [
        ("not-a-number", "必须是整数毫秒或占位符"),
        (-1, "超出范围"),
        (600_001, "超出范围"),
        (True, "必须是整数毫秒或占位符"),
    ],
)
def test_wait_ms_rejects_bad_values(ms, needle):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"].insert(0, {"action": "wait", "ms": ms})
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert needle in str(excinfo.value)


def test_click_and_press_key_steps_reach_the_client(client: UiaClient, fake_backend):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"] = [
        {"action": "click", "locate": {"name": "保存"}},
        {"action": "press_key", "keys": "ctrl+a"},
    ]
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is True
    assert [node.name for node in fake_backend.clicked] == ["保存"]
    assert fake_backend.keys_sent == ["^a"]


def test_type_text_step_types_literal_characters(client: UiaClient, fake_backend):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"] = [{"action": "type_text", "text": "12+34="}]
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is True
    assert fake_backend.typed == ["12+34="]


def test_actions_include_type_text():
    assert "type_text" in ACTIONS


# -- 顶层简写 / 窗口去歧义 ------------------------------------------------


def test_shorthand_top_level_adapter():
    data = {
        "name": "demo",
        "version": "1.0",
        "target": {"window_class": "Notepad"},
        "tools": [
            {"name": "read_note", "description": "读取", "steps": [{"action": "read_value"}]}
        ],
    }
    adapter = parse_adapter(data)
    assert adapter.name == "demo"
    assert adapter.tool_names() == ["read_note"]


def test_set_text_without_locate_is_allowed():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][0].pop("locate")
    adapter = parse_adapter(data)
    assert adapter.tool_names() == ["write_note"]


def test_click_without_locate_is_rejected():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][0] = {"action": "click"}
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert "click 需要 locate" in str(excinfo.value)


def test_prefer_exact_title_picks_the_matching_tab():
    from appport_bridge.solidify import AdapterRunner

    candidates = [
        {"title": "*其他文档.txt - Notepad", "pid": 1},
        {"title": "*目标.txt - Notepad", "pid": 1},
        {"title": "目标.txt - Notepad", "pid": 1},
    ]
    target = AdapterTarget("目标.txt", None, None)
    picked = AdapterRunner._prefer_exact_title(candidates, target)
    assert picked is not None
    assert picked["title"] == "目标.txt - Notepad"


def test_prefer_exact_title_ignores_star_and_suffix():
    from appport_bridge.solidify import AdapterRunner

    candidates = [{"title": "a.txt - Notepad", "pid": 1}, {"title": "*demo 文稿 - Notepad", "pid": 1}]
    picked = AdapterRunner._prefer_exact_title(
        candidates, AdapterTarget("demo 文稿", None, None)
    )
    assert picked == {"title": "*demo 文稿 - Notepad", "pid": 1}


def test_prefer_exact_title_returns_none_when_ambiguous():
    from appport_bridge.solidify import AdapterRunner

    candidates = [{"title": "a.txt - Notepad", "pid": 1}, {"title": "b.txt - Notepad", "pid": 1}]
    assert AdapterRunner._prefer_exact_title(candidates, AdapterTarget("Notepad", None, None)) is None


# -- 父链定位档 / 级联回放 ------------------------------------------------


def test_locate_path_is_parsed_and_validated():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][0]["locate"] = {
        "name": "保存",
        "path": [{"control_type": "Pane", "index": 0}, {"control_type": "Button", "index": 1}],
    }
    adapter = parse_adapter(data)
    step = adapter.tool("write_note")["steps"][0]
    assert step["locate"]["path"] == [
        {"control_type": "Pane", "index": 0},
        {"control_type": "Button", "index": 1},
    ]


@pytest.mark.parametrize(
    ("path", "needle"),
    [
        ([], "非空数组"),
        ([{"bogus": 1}], "未知字段"),
        ([{"control_type": "Pane", "index": "x"}], "index 必须是整数"),
        ([{"control_type": "Pane", "index": -1}], "不能为负"),
    ],
)
def test_locate_path_rejects_bad_shapes(path, needle):
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"][0]["locate"] = {"name": "保存", "path": path}
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert needle in str(excinfo.value)


def test_replay_reports_which_tier_matched(client: UiaClient):
    """回放结果要把实际命中的档位报出来，便于判断选择器是否退化。"""
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"] = [{"action": "click", "locate": {"automation_id": "SaveButton"}}]
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is True
    step = envelope["data"]["steps"][0]
    assert step["located_by"] == "automation_id"


def test_replay_cascades_to_path_when_name_misses(client: UiaClient, fake_backend):
    """name 档失配（控件名随内容变了）时，应自动降级到父链档并报告 located_by=path。"""
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"] = [
        {
            "action": "click",
            "locate": {
                "name": "这个控件名根本不存在",
                "path": [{"control_type": "Button", "index": 0}],
            },
        }
    ]
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is True
    assert envelope["data"]["steps"][0]["located_by"] == "path"
    assert [node.name for node in fake_backend.clicked] == ["保存"]


# -- read_value max_rows：列表按行读取 ---------------------------------------


def _rows_adapter(max_rows) -> dict:
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["params"] = [
        {
            "name": "limit",
            "type": "int",
            "description": "最多几行",
            "required": False,
            "default": 5,
        }
    ]
    data["tools"][0]["steps"] = [
        {
            "action": "read_value",
            "locate": {"automation_id": "10020", "control_type": "List"},
            "max_rows": max_rows,
        }
    ]
    return data


@pytest.mark.parametrize("max_rows", [5, "{{limit}}"])
def test_max_rows_accepts_int_or_placeholder(max_rows):
    adapter = parse_adapter(_rows_adapter(max_rows))
    step = adapter.tool("write_note")["steps"][0]
    assert step["max_rows"] == max_rows


@pytest.mark.parametrize(
    ("max_rows", "needle"),
    [
        ("not-a-number", "必须是整数或占位符"),
        (-1, "超出范围"),
        (5001, "超出范围"),
        (True, "必须是整数或占位符"),
    ],
)
def test_max_rows_rejects_bad_values(max_rows, needle):
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(_rows_adapter(max_rows))
    assert needle in str(excinfo.value)


def test_max_rows_only_allowed_on_read_value():
    data = json.loads(json.dumps(MINIMAL))
    data["tools"][0]["steps"] = [
        {"action": "click", "locate": {"name": "保存"}, "max_rows": 3}
    ]
    with pytest.raises(AdapterError) as excinfo:
        parse_adapter(data)
    assert "max_rows 只支持 read_value" in str(excinfo.value)


def test_replay_substitutes_max_rows_placeholder(client: UiaClient, fake_backend):
    """{{limit}} 回放时要换成真实整数，而不是把字面量丢给 read_value。"""
    from appport_bridge.uia import ControlNode, Rect

    list_node = ControlNode(
        control_type="List",
        name="",
        automation_id="10020",
        class_name="SysListView32",
        rect=Rect(0, 0, 1000, 700),
        handle="fake-list",
        children=[
            ControlNode(
                control_type="ListItem",
                name=f"row{i}",
                rect=Rect(0, i * 25, 1000, i * 25 + 25),
                handle=f"row-{i}",
                children=[
                    ControlNode(
                        control_type="Text",
                        name=f"row{i}",
                        rect=Rect(5, i * 25, 400, i * 25 + 25),
                        handle=f"cell-{i}",
                    )
                ],
            )
            for i in range(4)
        ],
    )
    root = ControlNode(
        control_type="Window",
        name="Things - Everything",
        class_name="EVERYTHING",
        rect=Rect(0, 0, 1000, 800),
        handle="fake-everything",
        children=[list_node],
    )
    fake_backend.list_windows = lambda: [root]  # type: ignore[method-assign]
    fake_backend.load_children = (  # type: ignore[method-assign]
        lambda node, max_depth=None, max_children=0: None
    )

    adapter_data = _rows_adapter("{{limit}}")
    adapter_data["adapter"]["target"] = {"window_title_contains": "Things"}
    adapter = parse_adapter(adapter_data)
    runner = AdapterRunner(client, adapter, sleep=lambda _s: None)
    envelope = runner.run("write_note", {"limit": 2})

    assert envelope["ok"] is True
    result = envelope["data"]["result"]
    assert result["source"] == "rows"
    assert result["row_count"] == 2
    assert [row[0] for row in result["rows"]] == ["row0", "row1"]


# -- 动作改变窗口标题后继续定位 ---------------------------------------------


EVERYTHING_PID = 7777


class _RenamingBackend(FakeBackend):
    """Everything 风格：往搜索框写词，窗口标题随即变成 ``<词> - Everything``。

    这类软件（一切把状态写进标题的：另存为、打开新文档、切页面）会踩中
    「开头解析一次窗口、后续步骤用旧标题」的坑，所以单独做一个后端来复现。
    """

    def __init__(self, config, *, initial_title: str, renamed_title: str) -> None:
        super().__init__(config)
        self.title = initial_title
        self.renamed_title = renamed_title

    def list_windows(self):
        from appport_bridge.uia import ControlNode, Rect

        self.list_windows_calls += 1
        return [
            ControlNode(
                control_type="Window",
                name=self.title,
                class_name="EVERYTHING",
                rect=Rect(0, 0, 1000, 800),
                handle=FakeWindowHandle("fake-everything", EVERYTHING_PID),
            )
        ]

    def load_children(self, node, *, max_depth: int, max_children: int = 0) -> None:
        from appport_bridge.uia import ControlNode, Rect

        self.load_calls.append((node.name, max_depth, max_children))
        if max_depth <= 0 or node.control_type != "Window":
            return
        search_box = ControlNode(
            control_type="Edit",
            name="",
            automation_id="10007",
            class_name="Edit",
            rect=Rect(10, 10, 400, 40),
            handle="fake-search",
        )
        rows = [
            ControlNode(
                control_type="ListItem",
                name=f"hit{i}",
                rect=Rect(0, 100 + i * 25, 1000, 125 + i * 25),
                handle=f"hit-{i}",
                children=[
                    ControlNode(
                        control_type="Text",
                        name=f"hit{i}",
                        rect=Rect(5, 100 + i * 25, 400, 125 + i * 25),
                        handle=f"hit-cell-{i}",
                    )
                ],
            )
            for i in range(3)
        ]
        result_list = ControlNode(
            control_type="List",
            name="",
            automation_id="10020",
            class_name="SysListView32",
            rect=Rect(0, 90, 1000, 780),
            handle="fake-list",
            children=rows,
        )
        node.children = [search_box, result_list]

    def set_value(self, node, text: str) -> bool:
        if getattr(node, "automation_id", None) == "10007":
            self.values[str(node.handle)] = text
            self.title = self.renamed_title.format(text=text)
            return True
        return super().set_value(node, text)


def _renaming_adapter() -> dict:
    data = _rows_adapter("{{limit}}")
    data["adapter"]["target"] = {"window_title_contains": "Everything"}
    data["tools"][0]["steps"] = [
        {
            "action": "set_text",
            "locate": {"automation_id": "10007", "control_type": "Edit"},
            "text": "{{query}}",
        },
        {
            "action": "read_value",
            "locate": {"automation_id": "10020", "control_type": "List"},
            "max_rows": "{{limit}}",
        },
    ]
    params = data["tools"][0]["params"]
    params.insert(0, {"name": "query", "type": "str", "description": "搜索词", "required": True, "default": None})
    return data


def test_replay_relocates_window_when_a_step_renames_it(fake_config):
    """第 1 步把标题从 "README.md - Everything" 改成 "appport - Everything"，第 2 步仍要能定位。"""
    from appport_bridge.uia import UiaClient

    backend = _RenamingBackend(
        fake_config,
        initial_title="README.md - Everything",
        renamed_title="{text} - Everything",
    )
    client = UiaClient(fake_config, backend=backend)
    runner = AdapterRunner(client, parse_adapter(_renaming_adapter()), sleep=lambda _s: None)

    envelope = runner.run("write_note", {"query": "appport", "limit": 2})

    assert envelope["ok"] is True, envelope
    data = envelope["data"]
    assert data["window"]["title"] == "appport - Everything"
    assert data["steps"][0].get("window_reresolved") is None
    assert data["steps"][1]["window_reresolved"] is True
    assert data["result"]["row_count"] == 2
    assert [row[0] for row in data["result"]["rows"]] == ["hit0", "hit1"]


def test_replay_falls_back_to_pid_when_title_no_longer_matches(fake_config):
    """标题改成连 target 都匹配不上的样子（如"无题 - Foo"）时，按旧 pid 收敛到该进程唯一的窗口。"""
    from appport_bridge.uia import UiaClient

    backend = _RenamingBackend(
        fake_config,
        initial_title="README.md - Everything",
        renamed_title="无题 - Foo",
    )
    client = UiaClient(fake_config, backend=backend)
    runner = AdapterRunner(client, parse_adapter(_renaming_adapter()), sleep=lambda _s: None)

    envelope = runner.run("write_note", {"query": "appport", "limit": 1})

    assert envelope["ok"] is True, envelope
    assert envelope["data"]["window"]["title"] == "无题 - Foo"
    assert envelope["data"]["result"]["row_count"] == 1


def test_replay_reports_window_not_found_when_relocation_also_fails(client: UiaClient):
    """重解析和 pid 收敛都救不回来时，仍然如实报 WINDOW_NOT_FOUND，不吞异常。"""
    data = json.loads(json.dumps(MINIMAL))
    data["adapter"]["target"] = {"window_title_contains": "不存在的窗口"}
    runner = AdapterRunner(client, parse_adapter(data), sleep=lambda _s: None)
    envelope = runner.run("write_note", {"text": "x"})
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "WINDOW_NOT_FOUND"


# -- 触发重解析的那一步：{{window.title}} 必须已经是新值 -------------------


def _renaming_expect_adapter(expect: dict | None) -> dict:
    """第 2 步是「触发重解析」的那一步，可在它上面挂 expect 校验取值时机。"""
    data = _renaming_adapter()
    step = {
        "action": "set_text",
        "locate": {"automation_id": "10007", "control_type": "Edit"},
        "text": "x",
    }
    if expect is not None:
        step["expect"] = expect
    data["tools"][0]["steps"] = [data["tools"][0]["steps"][0], step]
    return data


def _no_cache(config):
    """关掉定位缓存。

    窗口级缓存命中时会直接复用「同一个窗口」的旧节点，标题失配根本不会再
    走到重解析分支上（这本身是对的：窗口还是那个窗口）。要验证「重解析那一步
    的 {{window.title}} 取值时机」，就得让它真的走一遍重解析。
    """
    from dataclasses import replace

    from appport_bridge.config import CacheConfig

    return replace(config, cache=CacheConfig(enabled=False))


def test_triggering_step_sees_the_renamed_window_title(fake_config):
    """触发重解析的那一步自身，{{window.title}} 应取「重解析后」的新标题。

    语义定调：expect 在动作 + 重解析都完成之后求值。否则本来已经收敛好的
    一次回放，会因为比对时用的还是旧标题而莫名报 ADAPTER_EXPECT —— 而
    "把状态写进标题" 的软件（Everything / 另存为 / 切页面）恰恰最需要这种断言。
    """
    from appport_bridge.uia import UiaClient

    config = _no_cache(fake_config)
    backend = _RenamingBackend(
        config,
        initial_title="README.md - Everything",
        renamed_title="{text} - Everything",
    )
    client = UiaClient(config, backend=backend)
    runner = AdapterRunner(
        client,
        parse_adapter(_renaming_expect_adapter({"window": "{{window.title}}"})),
        sleep=lambda _s: None,
    )

    envelope = runner.run("write_note", {"query": "appport", "limit": 1})

    assert envelope["ok"] is True, envelope
    assert envelope["data"]["steps"][1]["window_reresolved"] is True
    # 若 scope 停留在旧标题，第 2 步的 expect 会拿 "README.md - Everything" 去比对
    assert envelope["data"]["steps"][1]["window_reresolved"] is True
    assert envelope["data"]["result"]["window"] == "appport - Everything"


def test_expect_still_fails_on_a_genuinely_wrong_title(fake_config):
    """新标题求值不能掩盖真实失败：expect 一个真的不对的标题仍要报 ADAPTER_EXPECT。"""
    from appport_bridge.uia import UiaClient

    config = _no_cache(fake_config)
    backend = _RenamingBackend(
        config,
        initial_title="README.md - Everything",
        renamed_title="{text} - Everything",
    )
    client = UiaClient(config, backend=backend)
    runner = AdapterRunner(
        client,
        parse_adapter(_renaming_expect_adapter({"window": "完全不相干的标题"})),
        sleep=lambda _s: None,
    )

    envelope = runner.run("write_note", {"query": "appport", "limit": 1})

    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "ADAPTER_EXPECT"
