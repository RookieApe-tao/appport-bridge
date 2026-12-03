"""Shared fixtures: a fake UIA backend so the test-suite needs no desktop."""

from __future__ import annotations

import pytest

from appport_bridge.config import Config
from appport_bridge.uia import ControlNode, Rect


#: 顶层窗口句柄：既要能当字符串键用（values/focused_ids），又要像真实 UIA 句柄
#: 一样暴露 ``process_id``——``--pid`` 是硬约束，没有 pid 就筛不出窗口。
NOTEPAD_PID = 4242
OTHER_PID = 4343


class FakeWindowHandle:
    """Minimal stand-in for a pywinauto ``UIAWrapper`` of a top-level window."""

    def __init__(self, name: str, process_id: int) -> None:
        self.name = name
        self.process_id = process_id

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"FakeWindowHandle({self.name!r}, pid={self.process_id})"


def make_list_windows() -> list[ControlNode]:
    return [
        ControlNode(
            control_type="Window",
            name="假记事本 - Notepad",
            class_name="Notepad",
            rect=Rect(100, 100, 900, 700),
            handle=FakeWindowHandle("fake-notepad", NOTEPAD_PID),
        ),
        ControlNode(
            control_type="Window",
            name="别的窗口",
            class_name="Other",
            rect=Rect(0, 0, 10, 10),
            handle=FakeWindowHandle("fake-other", OTHER_PID),
        ),
    ]


def make_children(
    node: ControlNode, *, max_depth: int, max_children: int = 0
) -> None:
    """Populate a small deterministic tree, honouring ``max_depth``."""
    if node.name != "假记事本 - Notepad":
        return
    if max_depth <= 0:
        return
    document = ControlNode(
        control_type="Document",
        name="文本编辑器",
        class_name="RichEditD2DPT",
        rect=Rect(120, 200, 880, 680),
        handle="fake-doc",
    )
    save_button = ControlNode(
        control_type="Button",
        name="保存",
        automation_id="SaveButton",
        class_name="Button",
        rect=Rect(800, 110, 860, 140),
        handle="fake-save",
    )
    disabled = ControlNode(
        control_type="Button",
        name="禁用按钮",
        class_name="Button",
        rect=Rect(700, 110, 760, 140),
        enabled=False,
        handle="fake-disabled",
    )
    if max_depth >= 2:
        document.children = [
            ControlNode(
                control_type="Text",
                name="深层文本",
                class_name="Text",
                rect=Rect(130, 210, 200, 230),
                handle="fake-deep",
            )
        ]
    node.children = [document, save_button, disabled]
    if max_children > 0 and len(node.children) > max_children:
        node.children = node.children[:max_children]
        node.truncated = True


class FakeBackend:
    """Implements the UiaBackend protocol entirely in memory."""

    name = "fake"

    def __init__(self, config: Config) -> None:
        self.config = config
        self.clicked: list[ControlNode] = []
        self.typed: list[str] = []
        self.keys_sent: list[str] = []
        self.focused: list[ControlNode] = []
        self.values: dict[str, str] = {"fake-doc": ""}
        self.clicks_at: list[tuple[int, int]] = []
        self.value_capable = True
        self.click_error: Exception | None = None
        self.focused_ids: set[str] = set()
        self.foreground_calls: list[ControlNode] = []
        # 前 N 次 list_windows 返回空列表，用来模拟 UIA 枚举抖动
        self.flaky_windows = 0
        self.list_windows_calls = 0
        #: 每次 load_children 的 (node.name, max_depth, max_children)
        self.load_calls: list[tuple[str, int, int]] = []
        #: 每次 probe 的 handle 字符串，用于断言缓存命中时确实做了活体校验
        self.probe_calls: list[str] = []
        #: handle → 伪造的 probe 返回值（None 表示元素已消失）
        self.probe_overrides: dict[str, dict | None] = {}
        #: handle → 最近一次真实 probe 的结果，``probe_drift`` 以它为底稿
        self.last_probes: dict[str, dict] = {}
        #: handle → 在真身上叠加的字段漂移，用来造「runtime_id 没变但身份变了」
        self.probe_drift: dict[str, dict] = {}
        #: 置 True 后所有 probe 都返回 None（元素已消失）
        self.elements_gone = False
        #: 每次 rebuild_windows() 递增，让已缓存的 runtime id 全部失效
        self.runtime_generation = 0
        self.runtime_ids: dict[str, tuple[int, ...]] = {}

    # -- protocol -----------------------------------------------------
    def list_windows(self) -> list[ControlNode]:
        self.list_windows_calls += 1
        if self.flaky_windows > 0:
            self.flaky_windows -= 1
            return []
        return make_list_windows()

    def load_children(
        self, node: ControlNode, *, max_depth: int, max_children: int = 0
    ) -> None:
        self.load_calls.append((node.name, max_depth, max_children))
        make_children(node, max_depth=max_depth, max_children=max_children)

    def click(self, node: ControlNode) -> None:
        if self.click_error is not None:
            raise self.click_error
        self.clicked.append(node)

    def click_at(self, x: int, y: int) -> None:
        self.clicks_at.append((x, y))

    def set_value(self, node: ControlNode, text: str) -> bool:
        if not self.value_capable:
            return False
        self.values[getattr(node.handle, "__str__", lambda: str(node.handle))()] = text
        self.values[str(node.handle)] = text
        return True

    def read_value(self, node: ControlNode) -> str | None:
        return self.values.get(str(node.handle))

    def focus(self, node: ControlNode) -> None:
        self.focused.append(node)
        self.focused_ids.add(str(node.handle))

    def type_text(self, node: ControlNode, text: str) -> None:
        self.typed.append(text)
        key = str(node.handle)
        self.values[key] = self.values.get(key, "") + text

    def send_keys(self, node: ControlNode, keys: str) -> None:
        self.keys_sent.append(keys)

    def window_text_snapshot(self, node: ControlNode) -> str:
        return self.values.get(str(node.handle), "")

    def find_text_target(self, node: ControlNode) -> ControlNode | None:
        for item in node.walk():
            if item.control_type.lower() == "document":
                return item
        return None

    def has_focus(self, node: ControlNode) -> bool:
        return str(node.handle) in self.focused_ids

    # -- locate cache support -----------------------------------------
    def probe(self, node: ControlNode) -> dict | None:
        """廉价读回控件身份；测试可用 ``probe_overrides`` / ``elements_gone`` 造假。

        ``probe_drift`` 是比 ``probe_overrides`` 更细的一层：它只覆盖指定的
        几个字段，runtime_id 默认保持原样——用来构造"runtime id 还是那个、
        名字/automation_id/pid 却变了"这种真实世界里会发生（元素被回收、
        句柄被复用）的漂移。缓存必须在这种情形下判陈旧，否则就会点到
        别的控件上。
        """
        key = str(node.handle)
        self.probe_calls.append(key)
        if key in self.probe_overrides:
            return self.probe_overrides[key]
        if self.elements_gone:
            return None
        payload = {
            "control_type": node.control_type,
            "name": node.name,
            "automation_id": node.automation_id,
            "class_name": node.class_name,
            "process_id": getattr(node.handle, "process_id", None),
            "runtime_id": list(self._runtime_id(key)),
        }
        self.last_probes[key] = dict(payload)
        drift = self.probe_drift.get(key)
        if drift:
            payload = {**payload, **drift}
        return payload

    def _runtime_id(self, key: str) -> tuple[int, ...]:
        """同一 handle 在同一代里返回稳定的 runtime id，代际切换即全部作废。"""
        cached = self.runtime_ids.get(key)
        if cached is None:
            cached = (self.runtime_generation, len(self.runtime_ids) + 1, hash(key) & 0xFFFF)
            self.runtime_ids[key] = cached
        return cached

    def rebuild_windows(self) -> None:
        """模拟窗口被关掉重开：所有元素的 runtime id 换代。"""
        self.runtime_generation += 1
        self.runtime_ids.clear()

    def force_foreground(self, node: ControlNode) -> bool:
        self.foreground_calls.append(node)
        return True


@pytest.fixture()
def fake_config() -> Config:
    """Config with humanization off so tests run instantly and deterministically."""
    from dataclasses import replace

    base = Config()
    return replace(
        base,
        humanize=replace(
            base.humanize,
            enabled=False,
            focus_settle_ms=0,
        ),
    )


@pytest.fixture()
def fake_backend(fake_config: Config) -> FakeBackend:
    return FakeBackend(fake_config)


@pytest.fixture()
def mover():
    from appport_bridge.humanize import RecordingMover

    return RecordingMover()


@pytest.fixture()
def client(fake_config: Config, fake_backend: FakeBackend, mover):
    from appport_bridge.uia import UiaClient

    return UiaClient(fake_config, backend=fake_backend, mover=mover)
