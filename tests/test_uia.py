"""Tests for the pure UIA layer, driven by the in-memory fake backend."""

from __future__ import annotations

import time

import pytest

from appport_bridge.uia import (
    ControlNode,
    ControlNotFoundError,
    Rect,
    UiaClient,
    UiaError,
    UiaTimeoutError,
    WINDOW_LOOKUP_ATTEMPTS,
    WindowAmbiguousError,
    WindowNotFoundError,
)
from conftest import FakeWindowHandle

WINDOW = "假记事本"


def test_list_windows_serialises_fields(client: UiaClient, fake_backend):
    windows = client.list_windows()
    assert [w["title"] for w in windows] == ["假记事本 - Notepad", "别的窗口"]
    first = windows[0]
    assert first["class_name"] == "Notepad"
    assert first["rect"]["width"] == 800
    assert first["enabled"] is True
    assert "pid" in first


def test_list_windows_deduplicates_host_and_content_windows(client: UiaClient, fake_backend):
    """UWP/WinUI 应用会为同一窗口报出宿主与内容两个节点，列表里只应出现一次。"""
    original = fake_backend.list_windows

    def duplicated() -> list[ControlNode]:
        nodes = original()
        # 同一窗口（同 pid、同标题、同类名、同矩形）再报一次。
        return nodes + [nodes[0]]

    fake_backend.list_windows = duplicated  # type: ignore[method-assign]
    windows = client.list_windows()
    assert [w["title"] for w in windows] == ["假记事本 - Notepad", "别的窗口"]


def test_list_windows_keeps_same_pid_windows_with_different_titles(client: UiaClient, fake_backend):
    """同一进程的多个窗口（如资源管理器多标签页）矩形可能相同，但标题不同，不能去重掉。"""

    def tabs() -> list[ControlNode]:
        return [
            ControlNode(
                control_type="Window",
                name="第一个标签 - 文件资源管理器",
                class_name="CabinetWClass",
                rect=Rect(0, 0, 800, 600),
                handle="tab-a",
            ),
            ControlNode(
                control_type="Window",
                name="第二个标签 - 文件资源管理器",
                class_name="CabinetWClass",
                rect=Rect(0, 0, 800, 600),
                handle="tab-b",
            ),
        ]

    fake_backend.list_windows = tabs  # type: ignore[method-assign]
    windows = client.list_windows()
    assert len(windows) == 2


def test_inspect_window_respects_depth_and_disabled_filter(client: UiaClient):
    shallow = client.inspect_window(WINDOW, max_depth=1)
    root = shallow["window"]
    assert root["name"] == "假记事本 - Notepad"
    names = [child["name"] for child in root["children"]]
    assert "文本编辑器" in names
    # 深度 1 时不再展开子节点
    assert all(
        "children" not in child or child["children"] == []
        for child in root["children"]
    )

    deep = client.inspect_window(WINDOW, max_depth=2, include_disabled=True)
    doc = next(c for c in deep["window"]["children"] if c["name"] == "文本编辑器")
    assert [c["name"] for c in doc["children"]] == ["深层文本"]
    assert any(c["name"] == "禁用按钮" for c in deep["window"]["children"])


def test_inspect_window_hides_disabled_by_default(client: UiaClient):
    tree = client.inspect_window(WINDOW, max_depth=2)
    assert all(c["name"] != "禁用按钮" for c in tree["window"]["children"])


def test_inspect_window_unknown_title_raises(client: UiaClient):
    with pytest.raises(WindowNotFoundError) as excinfo:
        client.inspect_window("根本不存在的窗口")
    assert excinfo.value.code == "WINDOW_NOT_FOUND"


def test_inspect_window_by_pid_needs_matching_pid(client: UiaClient):
    with pytest.raises(WindowNotFoundError):
        client.inspect_window("", pid=999999)


def test_click_control_uses_uia(client: UiaClient, fake_backend):
    result = client.click_control(WINDOW, name="保存")
    assert result["method"] == "uia"
    assert result["control"]["name"] == "保存"
    assert [n.name for n in fake_backend.clicked] == ["保存"]


def test_click_control_falls_back_to_coordinates(client: UiaClient, fake_backend, mover):
    fake_backend.click_error = RuntimeError("UIA 点击被拒绝")
    result = client.click_control(WINDOW, name="保存")
    assert result["method"] == "coordinates"
    assert "uia_error" in result
    # 坐标为控件矩形中心（拟人化层关闭时不做抖动）
    assert mover.clicks() == [(830, 125)]
    assert result["humanize"]["humanized"] is False


def test_click_control_coordinates_flag_skips_uia(client: UiaClient, fake_backend):
    result = client.click_control(WINDOW, name="保存", force_coordinates=True)
    assert result["method"] == "coordinates"
    assert fake_backend.clicked == []


def test_click_control_missing_control_raises(client: UiaClient):
    with pytest.raises(ControlNotFoundError):
        client.click_control(WINDOW, name="不存在的按钮")


def test_locate_requires_a_locator(client: UiaClient):
    with pytest.raises(ControlNotFoundError):
        client.locate(client._walk_window(WINDOW), name=None, automation_id=None)


def test_locate_prefers_automation_id(client: UiaClient):
    node, located_by = client.locate(
        client._walk_window(WINDOW), name="保存", automation_id="SaveButton"
    )
    assert node.name == "保存"
    assert located_by == "automation_id"


def test_locate_index_out_of_range(client: UiaClient):
    with pytest.raises(ControlNotFoundError) as excinfo:
        client.locate(client._walk_window(WINDOW), name="保存", index=5)
    assert "越界" in str(excinfo.value)


def test_set_text_value_pattern(client: UiaClient, fake_backend):
    result = client.set_text(WINDOW, "hello", mode="value")
    assert result["method"] == "value_pattern"
    assert fake_backend.values["fake-doc"] == "hello"


def test_set_text_type_fallback(client: UiaClient, fake_backend):
    fake_backend.value_capable = False
    result = client.set_text(WINDOW, "abc")
    assert result["method"] == "type"
    assert "".join(fake_backend.typed) == "abc"
    assert result["humanize"]["humanized"] is False
    assert result["verified"] is True


def test_set_text_value_mode_requires_value_pattern(client: UiaClient, fake_backend):
    fake_backend.value_capable = False
    with pytest.raises(UiaError) as excinfo:
        client.set_text(WINDOW, "abc", mode="value")
    assert excinfo.value.code == "VALUE_PATTERN_UNAVAILABLE"


def test_read_value_reads_control(client: UiaClient, fake_backend):
    fake_backend.values["fake-doc"] = "已写入"
    result = client.read_value(WINDOW)
    assert result["source"] == "control"
    assert result["value"] == "已写入"


def test_read_value_snapshot(client: UiaClient):
    result = client.read_value(WINDOW, snapshot=True)
    assert result["source"] == "window_snapshot"


def test_read_value_falls_back_to_snapshot(client: UiaClient, fake_backend):
    fake_backend.values.pop("fake-doc", None)
    result = client.read_value(WINDOW, name="文本编辑器")
    assert result["source"] == "window_snapshot"


def test_window_not_found_lists_hint(client: UiaClient):
    with pytest.raises(WindowNotFoundError) as excinfo:
        client._find_window("不存在")
    assert "当前可用窗口" in str(excinfo.value)


def test_inspect_window_retries_transient_enumeration(client: UiaClient, fake_backend):
    """枚举抖一次（第一次拿不到任何窗口）应自动重试成功，不抛 WINDOW_NOT_FOUND。"""
    fake_backend.flaky_windows = 1
    tree = client.inspect_window(WINDOW, max_depth=1)
    assert tree["window"]["name"] == "假记事本 - Notepad"
    assert fake_backend.list_windows_calls == 2


def test_inspect_window_reports_not_found_after_retries(client: UiaClient, fake_backend):
    """重试预算用完仍然抖动才报 WINDOW_NOT_FOUND，不会无限重试。"""
    fake_backend.flaky_windows = 5
    with pytest.raises(WindowNotFoundError) as excinfo:
        client.inspect_window(WINDOW, max_depth=1)
    assert excinfo.value.code == "WINDOW_NOT_FOUND"
    assert "窗口" in str(excinfo.value)
    assert fake_backend.list_windows_calls == WINDOW_LOOKUP_ATTEMPTS


def test_find_window_resilient_no_retry_when_found(client: UiaClient, fake_backend):
    client._find_window_resilient(WINDOW)
    assert fake_backend.list_windows_calls == 1


def test_control_node_walk_and_matches():
    tree = ControlNode(
        control_type="Window",
        name="root",
        children=[
            ControlNode(control_type="Button", name="b1", automation_id="a1"),
            ControlNode(control_type="Edit", name="e1"),
        ],
    )
    assert [n.name for n in tree.walk()] == ["root", "b1", "e1"]
    assert tree.children[0].matches(control_type="button")
    assert not tree.children[0].matches(name="e1")


def test_control_node_matches_coerces_numeric_selectors():
    """YAML 会把 ``automation_id: 10007`` 读成 int，UIA 那边始终是字符串。"""
    node = ControlNode(
        control_type="Edit",
        name="",
        automation_id="10007",
        class_name="Edit",
    )
    assert node.matches(automation_id=10007)
    assert node.matches(name=0) is False  # 数字不能匹配到空字符串
    assert ControlNode(control_type="Button", name="7").matches(name=7)


def test_inspect_window_truncates_wide_lists_and_flags_it(fake_config, fake_backend):
    """Everything 把整个结果集当子项暴露；超出上限要裁剪并在快照里标 truncated。"""
    from dataclasses import replace

    from appport_bridge.uia import UiaClient

    def truncating_load_children(node, *, max_depth, max_children=0):
        fake_backend.load_calls.append((node.name, max_depth, max_children))
        if not node.class_name == "Notepad":
            return
        rows = [
            ControlNode(
                control_type="ListItem",
                name=f"row{i}",
                rect=Rect(0, i * 25, 800, i * 25 + 25),
                handle=f"wide-{i}",
            )
            for i in range(10)
        ]
        if max_children > 0 and len(rows) > max_children:
            rows = rows[:max_children]
            node.truncated = True
        node.children = rows

    fake_backend.load_children = truncating_load_children  # type: ignore[method-assign]

    trimmed = replace(fake_config, tree=replace(fake_config.tree, max_children=3))
    client = UiaClient(trimmed, backend=fake_backend)
    tree = client.inspect_window(WINDOW, max_depth=1)

    assert len(tree["window"]["children"]) == 3
    assert tree["window"]["truncated"] is True
    # 上限必须真的透传给后端，否则截断无从发生
    assert fake_backend.load_calls[-1][2] == 3

    fake_backend.load_calls.clear()
    unlimited = UiaClient(fake_config, backend=fake_backend)
    full = unlimited.inspect_window(WINDOW, max_depth=1)
    assert len(full["window"]["children"]) == 10
    assert "truncated" not in full["window"]
    assert fake_backend.load_calls[-1][2] == fake_config.tree.max_children


def test_read_value_passes_max_children_through(client, fake_backend):
    """read_value 走的也是 _walk_window，同样要带上限。"""
    client.read_value(WINDOW, control_type="Document")
    assert fake_backend.load_calls[-1][2] == client.config.tree.max_children


def test_rect_geometry():
    rect = Rect(10, 20, 40, 60)
    assert rect.width == 30
    assert rect.height == 40
    assert rect.center == (25, 40)
    assert rect.to_dict()["bottom"] == 60


class _FakeHandle:
    """极简句柄：只记录 Invoke 与物理点击谁被调用。"""

    def __init__(self, *, invoke_error: Exception | None = None, pattern=None):
        self.invoked = 0
        self.clicked = 0
        self._invoke_error = invoke_error
        self._pattern = pattern
        self.iface_invoke = self

    def Invoke(self):
        if self._invoke_error is not None:
            raise self._invoke_error
        self.invoked += 1

    def click_input(self):
        self.clicked += 1

    def Click(self, **_kwargs):
        self.clicked += 1


class _FakePattern:
    def __init__(self, *, error: Exception | None = None):
        self.invoked = 0
        self._error = error

    def Invoke(self):
        if self._error is not None:
            raise self._error
        self.invoked += 1


class _FakeAuto:
    """冒充 uiautomation 模块的 PatternId。"""

    class PatternId:
        InvokePattern = 10000


def _node_with(handle: _FakeHandle) -> ControlNode:
    return ControlNode(control_type="Button", name="一", handle=handle)


def test_pywinauto_backend_prefers_invoke_pattern():
    from appport_bridge.uia import PywinautoBackend

    backend = object.__new__(PywinautoBackend)
    handle = _FakeHandle()
    backend.click(_node_with(handle))
    # InvokePattern 可用时不发真实鼠标点击（避免被遮挡吞掉）。
    assert (handle.invoked, handle.clicked) == (1, 0)


def test_pywinauto_backend_falls_back_to_physical_click():
    from appport_bridge.uia import PywinautoBackend

    backend = object.__new__(PywinautoBackend)
    handle = _FakeHandle(invoke_error=RuntimeError("没有 InvokePattern"))
    backend.click(_node_with(handle))
    assert (handle.invoked, handle.clicked) == (0, 1)


def test_uiautomation_backend_prefers_invoke_pattern():
    from appport_bridge.uia import UiautomationBackend

    backend = object.__new__(UiautomationBackend)
    backend._auto = _FakeAuto()
    pattern = _FakePattern()
    handle = _FakeHandle(pattern=pattern)
    handle.GetPattern = lambda _pid: pattern  # type: ignore[attr-defined]
    backend.click(_node_with(handle))
    assert (pattern.invoked, handle.clicked) == (1, 0)


def test_uiautomation_backend_falls_back_to_physical_click():
    from appport_bridge.uia import UiautomationBackend

    backend = object.__new__(UiautomationBackend)
    backend._auto = _FakeAuto()
    handle = _FakeHandle()
    handle.GetPattern = lambda _pid: None  # type: ignore[attr-defined]
    backend.click(_node_with(handle))
    assert handle.clicked == 1


# --------------------------------------------------------------------------
# Timeout guard: a stuck call must not poison every later call.
# --------------------------------------------------------------------------


def test_guarded_worker_retires_stuck_thread_after_timeout():
    """超时后必须换一条干净线程，否则整个 client 会被那一次卡死永久拖垮。

    历史 bug：所有调用共用一个队列 + 一条线程，超时后卡死的线程仍在消费
    队列，后续每次调用都排队等它，于是每次都超时——一次 UIA_TIMEOUT 就能
    让 UiaClient 从此再也调不通任何东西。
    """
    from appport_bridge.uia import _GuardedWorker

    worker = _GuardedWorker(0.2)

    def stuck() -> str:
        time.sleep(2.0)
        return "never"

    with pytest.raises(UiaTimeoutError):
        worker.call(stuck)

    # 卡住的调用还挂在老线程上，但新调用必须立刻能跑。
    assert worker.call(lambda: "recovered") == "recovered"
    assert worker.call(lambda: "still fine") == "still fine"


def test_guarded_worker_forwards_exceptions():
    from appport_bridge.uia import _GuardedWorker

    worker = _GuardedWorker(1.0)

    def boom() -> None:
        raise ValueError("backend exploded")

    with pytest.raises(ValueError, match="backend exploded"):
        worker.call(boom)
    # 异常不是超时，线程应当继续复用（没有卡住）。
    assert worker.call(lambda: 42) == 42


def test_find_window_resilient_retries_after_timeout(fake_backend, client):
    """窗口枚举超时也应重试一次（新线程通常就通了）。"""
    original = fake_backend.list_windows
    calls = {"n": 0}

    def flaky() -> list[ControlNode]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise UiaTimeoutError("模拟枚举超时")
        return original()

    fake_backend.list_windows = flaky  # type: ignore[method-assign]
    node = client._find_window_resilient(WINDOW, retry_delay=0.0)
    assert node.name == "假记事本 - Notepad"
    assert calls["n"] == 2


def test_find_window_resilient_reraises_timeout_when_always_stuck(fake_backend, client):
    def always_timeout() -> list[ControlNode]:
        raise UiaTimeoutError("一直超时")

    fake_backend.list_windows = always_timeout  # type: ignore[method-assign]
    with pytest.raises(UiaTimeoutError):
        client._find_window_resilient(WINDOW, retry_delay=0.0)


# --------------------------------------------------------------------------
# 列表行抽取（read_value max_rows）：文件管理器的结果列表要按行返回
# --------------------------------------------------------------------------


def _cell(text: str, left: int, right: int, *, kind: str = "Text") -> ControlNode:
    return ControlNode(
        control_type=kind,
        name=text,
        class_name=kind,
        rect=Rect(left, 100, right, 125),
        handle=f"cell-{text}-{left}",
    )


def _header(*columns: tuple[str, int, int]) -> ControlNode:
    return ControlNode(
        control_type="Header",
        name="标头控件",
        class_name="SysHeader32",
        rect=Rect(0, 100, 1000, 125),
        handle="header",
        children=[
            ControlNode(
                control_type="HeaderItem",
                name=name,
                rect=Rect(left, 100, right, 125),
                handle=f"header-{name}",
            )
            for name, left, right in columns
        ],
    )


def _row(*cells: ControlNode) -> ControlNode:
    return ControlNode(
        control_type="ListItem",
        name=cells[0].name if cells else "",
        rect=Rect(0, 100, 1000, 125),
        handle=f"row-{id(cells)}",
        children=list(cells),
    )


def test_extract_rows_aligns_cells_by_header_columns():
    """空单元格也要占位，否则同一列表里各记录字段会错位。"""
    from appport_bridge.uia import extract_rows

    node = ControlNode(
        control_type="List",
        name="",
        rect=Rect(0, 0, 1000, 700),
        handle="list",
        children=[
            _header(("名称", 0, 400), ("路径", 400, 800), ("大小", 800, 900), ("修改时间", 900, 1000)),
            # 没有「大小」单元格 —— 目录行就是这样。
            _row(_cell("a.txt", 5, 60), _cell("C:\\tmp", 405, 600), _cell("2026/12/2 10:00", 905, 1000)),
            _row(_cell("b.txt", 5, 60), _cell("C:\\tmp", 405, 600), _cell("1 KB", 805, 850)),
        ],
    )
    rows = extract_rows(node, max_rows=5)
    assert rows == [
        ["a.txt", "C:\\tmp", "", "2026/12/2 10:00"],
        ["b.txt", "C:\\tmp", "1 KB", ""],
    ]


def test_extract_rows_falls_back_to_visual_order_without_header():
    from appport_bridge.uia import extract_rows

    node = ControlNode(
        control_type="List",
        name="",
        rect=Rect(0, 0, 1000, 700),
        handle="list",
        children=[
            _row(_cell("左", 10, 100), _cell("右", 500, 600)),
        ],
    )
    assert extract_rows(node, max_rows=5) == [["左", "右"]]


def test_extract_rows_uses_row_name_for_single_column_list():
    """只有一个值、没有单元格子节点时，行自己的 name 就是那一列。"""
    from appport_bridge.uia import extract_rows

    node = ControlNode(
        control_type="List",
        name="",
        rect=Rect(0, 0, 1000, 700),
        handle="list",
        children=[_row(_cell("grep.exe", 0, 0))],
    )
    node.children[0].children = []
    node.children[0].name = "grep.exe"
    assert extract_rows(node, max_rows=5) == [["grep.exe"]]


def test_extract_rows_respects_max_rows_and_ignores_non_lists():
    from appport_bridge.uia import extract_rows

    node = ControlNode(
        control_type="List",
        name="",
        rect=Rect(0, 0, 1000, 700),
        handle="list",
        children=[
            _row(_cell(f"row{i}", 0, 100)) for i in range(4)
        ],
    )
    assert extract_rows(node, max_rows=2) == [["row0"], ["row1"]]
    assert extract_rows(node, max_rows=0) == []
    plain = ControlNode(control_type="Pane", name="", handle="pane", children=[_cell("x", 0, 10)])
    assert extract_rows(plain, max_rows=5) == []


def test_read_value_max_rows_returns_rows_envelope(client, fake_backend):
    """max_rows>0 时返回 source=rows，value 仍给一份可读的拼接文本。"""
    from appport_bridge.uia import extract_rows  # noqa: F401 - 确保导出

    list_node = ControlNode(
        control_type="List",
        name="",
        automation_id="10020",
        class_name="SysListView32",
        rect=Rect(0, 0, 1000, 700),
        handle="fake-list",
        children=[_row(_cell("a.txt", 5, 60), _cell("C:\\tmp", 405, 600))],
    )
    fake_backend.values["fake-list"] = "标头控件\n名称\n路径"

    root = ControlNode(
        control_type="Window",
        name="Things - Everything",
        class_name="EVERYTHING",
        rect=Rect(0, 0, 1000, 800),
        handle="fake-everything",
        children=[list_node],
    )
    fake_backend.list_windows = lambda: [root]  # type: ignore[method-assign]
    fake_backend.load_children = lambda node, max_depth=None, max_children=0: None  # type: ignore[method-assign]

    result = client.read_value("Things", automation_id="10020", max_rows=3)
    assert result["source"] == "rows"
    assert result["row_count"] == 1
    assert result["rows"] == [["a.txt", "C:\\tmp"]]
    assert result["value"] == "a.txt | C:\\tmp"


def test_read_value_without_max_rows_keeps_legacy_shape(client, fake_backend):
    fake_backend.values["fake-doc"] = "hello"
    result = client.read_value(WINDOW, control_type="Document")
    assert result["source"] == "control"
    assert result["value"] == "hello"
    assert "rows" not in result


# ------------------------------------------------- --pid 作为窗口约束（不是兜底）


def _two_same_prefix_windows(pid_a: int = 21764, pid_b: int = 38756) -> list[ControlNode]:
    """验收方复现用的形状：同前缀、同进程类的两个窗口，pid 不同。"""
    return [
        ControlNode(
            control_type="Window",
            name="alpha 笔记 - Notepad",
            class_name="Notepad",
            rect=Rect(100, 100, 500, 400),
            handle=FakeWindowHandle("alpha", pid_a),
        ),
        ControlNode(
            control_type="Window",
            name="alpha 副本 - Notepad",
            class_name="Notepad",
            rect=Rect(600, 100, 1000, 400),
            handle=FakeWindowHandle("beta", pid_b),
        ),
    ]


def test_find_window_pid_scopes_before_title(client: UiaClient, fake_backend):
    """给了 pid 就不能再"标题命中就返回"：必须只在 pid 的子集里匹配。"""
    fake_backend.list_windows = (  # type: ignore[method-assign]
        lambda: _two_same_prefix_windows()
    )
    node = client._find_window("alpha", pid=38756)
    assert node.name == "alpha 副本 - Notepad"

    node = client._find_window("alpha", pid=21764)
    assert node.name == "alpha 笔记 - Notepad"


def test_find_window_pid_only_returns_single_window(client: UiaClient, fake_backend):
    fake_backend.list_windows = (  # type: ignore[method-assign]
        lambda: _two_same_prefix_windows()
    )
    node = client._find_window("", pid=21764)
    assert node.name == "alpha 笔记 - Notepad"


def test_find_window_pid_only_multiple_windows_raises_ambiguous(
    client: UiaClient, fake_backend
):
    """一个进程多个窗口时不能随便挑，必须让调用方用标题消歧。"""

    def two_windows() -> list[ControlNode]:
        return [
            ControlNode(
                control_type="Window",
                name="标签一 - 文件资源管理器",
                class_name="CabinetWClass",
                rect=Rect(0, 0, 800, 600),
                handle=FakeWindowHandle("tab-a", 555),
            ),
            ControlNode(
                control_type="Window",
                name="标签二 - 文件资源管理器",
                class_name="CabinetWClass",
                rect=Rect(0, 0, 800, 600),
                handle=FakeWindowHandle("tab-b", 555),
            ),
        ]

    fake_backend.list_windows = two_windows  # type: ignore[method-assign]
    with pytest.raises(WindowAmbiguousError) as excinfo:
        client._find_window("", pid=555)
    assert excinfo.value.code == "WINDOW_AMBIGUOUS"
    assert "2 个窗口" in str(excinfo.value)
    assert "--window" in str(excinfo.value)


def test_find_window_pid_and_title_must_both_match(client: UiaClient, fake_backend):
    """pid 命中但标题不在该进程里 → 报错，绝不退到别的 pid 的同名窗口。"""
    fake_backend.list_windows = (  # type: ignore[method-assign]
        lambda: _two_same_prefix_windows()
    )
    with pytest.raises(WindowNotFoundError) as excinfo:
        client._find_window("alpha 副本", pid=21764)
    assert excinfo.value.code == "WINDOW_NOT_FOUND"
    assert "pid=21764" in str(excinfo.value)


def test_find_window_unknown_pid_reports_not_found(client: UiaClient, fake_backend):
    fake_backend.list_windows = (  # type: ignore[method-assign]
        lambda: _two_same_prefix_windows()
    )
    with pytest.raises(WindowNotFoundError) as excinfo:
        client._find_window("alpha", pid=999999)
    assert "pid=999999" in str(excinfo.value)


def test_find_window_without_any_constraint_raises(client: UiaClient):
    with pytest.raises(WindowNotFoundError) as excinfo:
        client._find_window("")
    assert "请用 --window / --pid" in str(excinfo.value)


def test_inspect_window_pid_does_not_fall_back_to_prefix_match(
    client: UiaClient, fake_backend
):
    """验收方原始复现：标题前缀命中 beta，但 --pid 指向 alpha，必须拿 alpha。"""
    fake_backend.list_windows = (  # type: ignore[method-assign]
        lambda: _two_same_prefix_windows()
    )
    fake_backend.load_children = lambda node, max_depth=None, max_children=0: None  # type: ignore[method-assign]
    report = client.inspect_window("alpha", pid=21764, max_depth=1)
    assert report["window"]["name"] == "alpha 笔记 - Notepad"


# --------------------------------------------------------------------------
# press_key：现在也是 MCP 原语，repeat / interval_ms 是新增的可观测行为
# --------------------------------------------------------------------------


def test_press_key_sends_the_normalised_chord(client: UiaClient, fake_backend):
    result = client.press_key(WINDOW, "enter")
    assert fake_backend.keys_sent == ["{ENTER}"]
    assert result["normalized"] == "{ENTER}"
    assert result["repeat"] == 1
    assert result["method"] == "keys"


def test_press_key_repeat_sends_the_chord_n_times(client: UiaClient, fake_backend):
    result = client.press_key(WINDOW, "tab", repeat=3)
    assert fake_backend.keys_sent == ["{TAB}", "{TAB}", "{TAB}"]
    assert result["repeat"] == 3


def test_press_key_interval_ms_controls_the_gap(
    client: UiaClient, fake_backend, monkeypatch
):
    """显式给了 interval_ms 就用它，不要再去问 humanize 要延迟。"""
    slept: list[float] = []
    monkeypatch.setattr("appport_bridge.uia.time.sleep", slept.append)
    client.press_key(WINDOW, "down", repeat=3, interval_ms=250)
    # 三次发送之间各睡一次，共 2 次，且都是 0.25s
    assert slept == [0.25, 0.25]


def test_press_key_zero_interval_falls_back_to_humanize(
    client: UiaClient, fake_backend, monkeypatch
):
    """interval_ms=0 表示沿用 [humanize] 的键入节奏，而不是完全不睡。"""
    calls: list[int] = []
    monkeypatch.setattr(
        client.humanize, "typing_delay", lambda: calls.append(len(calls))
    )
    client.press_key(WINDOW, "down", repeat=2)
    assert calls == [0]


def test_press_key_rejects_bad_repeat(client: UiaClient):
    with pytest.raises(UiaError) as excinfo:
        client.press_key(WINDOW, "enter", repeat=0)
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_press_key_rejects_negative_interval(client: UiaClient):
    with pytest.raises(UiaError) as excinfo:
        client.press_key(WINDOW, "enter", interval_ms=-1)
    assert excinfo.value.code == "INVALID_ARGUMENT"

