"""UI Automation wrapper.

The module is split in two layers:

* a **pure** layer (:class:`ControlNode`, tree walking, locating, depth
  limiting, serialisation) that is fully testable without a desktop, and
* a **backend** layer (:class:`PywinautoBackend`, :class:`UiautomationBackend`)
  that owns every COM call.

pywinauto is preferred (spec requirement); ``uiautomation`` is used when
pywinauto is unavailable.  All COM work for a process happens on a single
dedicated worker thread — COM proxies are apartment-bound, so reusing one
thread keeps the proxies valid — and each call runs under a timeout guard
derived from ``[timeouts] com_timeout_ms`` so a wedged target application
cannot hang the bridge forever.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol, Sequence

from .config import CacheConfig, Config, LocateConfig, TimeoutsConfig
from .humanize import Humanize, MouseMover

__all__ = [
    "ControlNode",
    "Rect",
    "UiaClient",
    "UiaError",
    "UiaTimeoutError",
    "WindowNotFoundError",
    "WindowAmbiguousError",
    "ControlNotFoundError",
    "PywinautoBackend",
    "UiautomationBackend",
    "select_backend",
    "normalize_keys",
    "escape_literal_text",
    "extract_rows",
    "WINDOW_LOOKUP_ATTEMPTS",
]


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class UiaError(Exception):
    """Base error carrying a machine readable ``code``."""

    def __init__(self, message: str, *, code: str = "UIA_ERROR") -> None:
        super().__init__(message)
        self.code = code


class UiaTimeoutError(UiaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="UIA_TIMEOUT")


class WindowNotFoundError(UiaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="WINDOW_NOT_FOUND")


class WindowAmbiguousError(UiaError):
    """给定的筛选条件（例如只有 ``--pid``）命中了多个窗口，必须让调用方消歧。

    这类错误**不能**用"随便挑一个"糊过去：桌面软件同名窗口很常见，猜错的代价
    是操作到别人的窗口。所以只在调用方给的约束真的收敛不了时才抛。
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, code="WINDOW_AMBIGUOUS")


class ControlNotFoundError(UiaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONTROL_NOT_FOUND")


class BackendUnavailableError(UiaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="BACKEND_UNAVAILABLE")


# --------------------------------------------------------------------------
# Pure data model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    def to_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width,
            "height": self.height,
        }


EMPTY_RECT = Rect(0, 0, 0, 0)

# 窗口枚举偶发抖动（应用刚切前台、标签页重建）时的重试预算。
WINDOW_LOOKUP_ATTEMPTS = 2
WINDOW_LOOKUP_RETRY_DELAY_S = 0.25


@dataclass
class ControlNode:
    """A backend-neutral UI Automation element.

    ``handle`` keeps the backend object that the pure layer must never touch;
    it is only dereferenced inside the guarded worker thread.
    """

    control_type: str = ""
    name: str = ""
    automation_id: str = ""
    class_name: str = ""
    rect: Rect = EMPTY_RECT
    enabled: bool = True
    is_password: bool = False
    handle: Any = None
    children: list["ControlNode"] = field(default_factory=list)
    #: 枚举子节点时因超出上限被裁剪过。裁剪必须能被调用方看见，否则
    #: 「没有匹配到」会变成「其实有，只是没走那么深」的静默错误。
    truncated: bool = False

    def walk(self) -> Iterable["ControlNode"]:
        yield self
        for child in self.children:
            yield from child.walk()

    def to_dict(self, *, depth: int = 0, max_depth: int | None = None) -> dict:
        payload: dict[str, Any] = {
            "control_type": self.control_type,
            "name": self.name,
            "automation_id": self.automation_id,
            "class_name": self.class_name,
            "rect": self.rect.to_dict(),
            "enabled": self.enabled,
        }
        if self.is_password:
            # 只在是密码框时出现，避免给所有节点平白加一个字段
            payload["is_password"] = True
        if max_depth is not None and depth >= max_depth:
            payload["truncated"] = bool(self.children) or self.truncated
            return payload
        payload["children"] = [
            child.to_dict(depth=depth + 1, max_depth=max_depth)
            for child in self.children
        ]
        if self.truncated:
            payload["truncated"] = True
        return payload

    def matches(
        self,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
    ) -> bool:
        # UIA 的 Name / AutomationId / ClassName 一律是字符串，但调用方可能从
        # YAML / JSON 里拿到纯数字被解析成 int（``automation_id: 10007``，
        # Everything 就是这样）。两边都按字符串比，避免"值明明一样却匹配不上"。
        if name is not None and self.name != str(name):
            return False
        if automation_id is not None and self.automation_id != str(automation_id):
            return False
        if control_type is not None and self.control_type.lower() != str(control_type).lower():
            return False
        if class_name is not None and self.class_name != str(class_name):
            return False
        return True


# --------------------------------------------------------------------------
# 列表行抽取
# --------------------------------------------------------------------------

# 列表容器里"一行"就是这些控件类型；Win32 ListView 走 ListItem，
# UIA Table/DataGrid 走 DataItem，TreeView 走 TreeItem。
_ROW_TYPES = ("listitem", "treeitem", "dataitem", "row")

# 一行的多个单元格（列）在这些容器下，Text 是叶子单元格本身。
_CELL_TYPES = ("text", "edit", "image", "textbox")


def _column_spans(node: ControlNode) -> list[tuple[int, int, str]]:
    """读表头（``Header`` -> ``HeaderItem``）得到列边界与列名。

    拿不到表头就返回空列表，调用方退回「按左边界排序」的降级路径。
    """
    for child in node.children:
        if (child.control_type or "").lower() != "header":
            continue
        spans: list[tuple[int, int, str]] = []
        for item in child.children:
            if (item.control_type or "").lower() != "headeritem":
                continue
            rect = item.rect
            spans.append((rect.left, rect.right, (item.name or "").strip()))
        if spans:
            spans.sort(key=lambda span: span[0])
            return spans
    return []


def _cell_texts(
    row: ControlNode, spans: list[tuple[int, int, str]] | None = None
) -> list[str]:
    """按视觉顺序返回一行里各单元格的文本。

    有表头时按列归位（空单元格补空串），保证同一列表里每行长度一致、
    字段能对齐；没有表头就按左边界排序。没有子节点时退回行自己的
    ``name`` —— 只有一列的场景很常见，此时 ``name`` 就是那一列的值。
    """
    cells: list[tuple[ControlNode, str]] = []
    stack = list(row.children)
    while stack:
        node = stack.pop()
        kind = (node.control_type or "").lower()
        if kind in _CELL_TYPES:
            cells.append((node, (node.name or "").strip()))
            continue
        stack.extend(node.children)
    if not cells:
        text = (row.name or "").strip()
        return [text] if text else []
    if spans:
        aligned = ["" for _ in spans]
        for cell, text in cells:
            center = (cell.rect.left + cell.rect.right) // 2
            for index, (left, right, _) in enumerate(spans):
                if left <= center < right:
                    if not aligned[index]:
                        aligned[index] = text
                    break
        return aligned
    cells.sort(key=lambda item: item[0].rect.left)
    return [text for _, text in cells]


def extract_rows(node: ControlNode, max_rows: int = 0) -> list[list[str]]:
    """把列表容器拆成 ``[[单元格, ...], ...]``；不是列表就返回空列表。

    ``read_value`` 对容器的默认通道是把所有子孙文本拼成一段字符串，顺序
    和列归属都丢了。文件管理器的结果列表要求"一行是一条记录、字段能对齐"，
    所以这里按行节点聚合，再用表头列边界归位（无表头时按左边界排序），
    行数上限由 ``max_rows`` 控制（``0`` 表示不抽取）。
    """
    if max_rows <= 0:
        return []
    spans = _column_spans(node)
    rows: list[list[str]] = []
    for child in node.children:
        if (child.control_type or "").lower() in _ROW_TYPES:
            cells = _cell_texts(child, spans)
            if cells:
                rows.append(cells)
                if len(rows) >= max_rows:
                    break
    return rows


# --------------------------------------------------------------------------
# Backend protocol
# --------------------------------------------------------------------------


class UiaBackend(Protocol):
    """Operations a concrete UI Automation backend must implement."""

    name: str

    def list_windows(self) -> list[ControlNode]: ...

    def load_children(
        self, node: ControlNode, *, max_depth: int, max_children: int = 0
    ) -> None: ...

    def probe(self, node: ControlNode) -> dict[str, Any] | None:
        """廉价地读回控件身份（不许枚举子节点），元素已消失返回 ``None``。"""

    def click(self, node: ControlNode) -> None: ...

    def click_at(self, x: int, y: int) -> None: ...

    def set_value(self, node: ControlNode, text: str) -> bool:
        """Return ``True`` when a ValuePattern write succeeded."""

    def read_value(self, node: ControlNode) -> str | None: ...

    def focus(self, node: ControlNode) -> None: ...

    def type_text(self, node: ControlNode, text: str) -> None: ...

    def send_keys(self, node: ControlNode, keys: str) -> None:
        """Send a key chord (``ctrl+s``, ``enter``, ``tab``) to ``node``."""

    def window_text_snapshot(self, node: ControlNode) -> str: ...

    def find_text_target(self, node: ControlNode) -> ControlNode | None:
        """Return the window's primary text-bearing control, if any."""

    def has_focus(self, node: ControlNode) -> bool:
        """Return True when ``node`` currently owns the keyboard focus."""

    def force_foreground(self, node: ControlNode) -> bool:
        """Bring the window to the front; needed before simulated typing."""


# --------------------------------------------------------------------------
# Timeout guarded worker
# --------------------------------------------------------------------------


class _GuardedWorker:
    """Run every backend call on one dedicated, COM-initialised thread.

    UIA 调用卡住时 Python 侧**无法**把它打断（COM 是阻塞在跨进程
    SendMessage 上），所以超时后只能「弃用这条线程」：每次超时都把当前
    线程和它的队列一起退役，下一次调用另起一条干净线程。

    早期实现是所有调用共用一个队列 + 一条线程，超时后那条卡死的线程
    仍然在消费队列，于是后续每一次调用都排在它后面依次超时——**一次
    超时就把整个 client 永久废掉**。demo 里"间歇性 UIA_TIMEOUT"就是
    这个连锁反应，不是目标软件慢。
    """

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self._queue: queue.Queue[Any] | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure_thread(self) -> queue.Queue[Any]:
        if self._thread is not None and self._thread.is_alive():
            assert self._queue is not None
            return self._queue
        # 新建一条线程，并配一条属于它的队列：旧线程即使还卡着，
        # 也只会消费旧队列，不会抢走新任务。
        self._queue = queue.Queue()
        self._thread = threading.Thread(
            target=self._loop, args=(self._queue,), name="appport-uia", daemon=True
        )
        self._thread.start()
        return self._queue

    def _loop(self, work: "queue.Queue[Any]") -> None:
        try:
            import comtypes

            comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED
        except Exception:  # pragma: no cover - best effort
            pass
        while True:
            job = work.get()
            if job is None:
                return
            fn, box, done = job
            try:
                box["result"] = fn()
            except BaseException as exc:  # noqa: BLE001 - forwarded to caller
                box["error"] = exc
            finally:
                done.set()

    def _retire_thread(self) -> None:
        """放弃当前线程（它可能永远卡在 COM 调用里），下次调用另起一条。"""
        self._thread = None
        self._queue = None

    def call(self, fn: Callable[[], Any]) -> Any:
        box: dict[str, Any] = {}
        done = threading.Event()
        with self._lock:
            work = self._ensure_thread()
            work.put((fn, box, done))
        if not done.wait(self.timeout_s):
            with self._lock:
                self._retire_thread()
            raise UiaTimeoutError(
                f"UI Automation 调用超过 {self.timeout_s * 1000:.0f} ms 未返回"
            )
        if "error" in box:
            raise box["error"]
        return box.get("result")


# --------------------------------------------------------------------------
# pywinauto backend
# --------------------------------------------------------------------------


def _pywinauto_rect(control: Any) -> Rect:
    try:
        r = control.rectangle()
        return Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return EMPTY_RECT


def _pywinauto_is_password(control: Any) -> bool:
    """IUIAutomationElement::get_CurrentIsPassword，取不到就当不是密码框。"""
    for getter in (
        lambda: control.element_info.element.CurrentIsPassword,
        lambda: control.is_password(),
    ):
        try:
            return bool(getter())
        except Exception:
            continue
    return False


class PywinautoBackend:
    """Backend built on pywinauto's ``uia`` control wrappers."""

    name = "pywinauto"

    def __init__(self, timeouts: TimeoutsConfig) -> None:
        self.timeouts = timeouts
        self._desktop_factory: Callable[[], Any] | None = None
        self._apply_timings()

    def _apply_timings(self) -> None:
        try:
            from pywinauto.timings import Timings

            Timings.window_find_timeout = self.timeouts.search_timeout_ms / 1000.0
            Timings.exists_timeout = self.timeouts.search_timeout_ms / 1000.0
            Timings.after_click_wait = 0.05
        except Exception:  # pragma: no cover - only when pywinauto is absent
            pass

    def _desktop(self) -> Any:
        if self._desktop_factory is not None:
            return self._desktop_factory()
        from pywinauto import Desktop

        return Desktop(backend="uia")

    @staticmethod
    def _window_node(control: Any) -> ControlNode:
        info = control.element_info
        return ControlNode(
            control_type=str(info.control_type or ""),
            name=str(info.name or ""),
            automation_id=str(info.automation_id or ""),
            class_name=str(info.class_name or ""),
            rect=_pywinauto_rect(control),
            enabled=bool(control.is_enabled()),
            is_password=_pywinauto_is_password(control),
            handle=control,
        )

    def list_windows(self) -> list[ControlNode]:
        nodes: list[ControlNode] = []
        for control in self._desktop().windows():
            try:
                nodes.append(self._window_node(control))
            except Exception:
                continue
        return nodes

    def load_children(
        self, node: ControlNode, *, max_depth: int, max_children: int = 0
    ) -> None:
        if not node.handle or max_depth <= 0:
            return
        children: list[ControlNode] = []
        # 关键：必须走 iter_children() 的懒生成器。Everything 这类把整个
        # 结果集当子项暴露的软件（实测 9300+ 个 ListItem）用 children()
        # 一次物化要 40s+，超过 com_timeout_ms 就整次调用失败；懒遍历只
        # 按上限取前 N 个，约 2.7ms/项。
        try:
            iterator = node.handle.iter_children()
            for handle in iterator:
                if max_children > 0 and len(children) >= max_children:
                    node.truncated = True
                    break
                try:
                    children.append(self._window_node(handle))
                except Exception:
                    continue
        except Exception:
            node.children = children
            return
        node.children = children
        for child in children:
            self.load_children(
                child, max_depth=max_depth - 1, max_children=max_children
            )

    def probe(self, node: ControlNode) -> dict[str, Any] | None:
        """读回控件的身份，用来判断缓存里的元素还活着没有。

        只碰 COM 属性（不发 FindAll、不枚举子节点），因此单次约 1-3ms；
        UIA 元素被销毁后属性访问会抛 ``COMError``，这里统一折成 ``None``。
        """
        handle = node.handle
        if handle is None:
            return None
        info = handle.element_info
        try:
            return {
                "control_type": str(info.control_type or ""),
                "name": str(info.name or ""),
                "automation_id": str(info.automation_id or ""),
                "class_name": str(info.class_name or ""),
                "process_id": info.process_id,
                "runtime_id": list(info.runtime_id or []),
                "rect": _pywinauto_rect(handle).to_dict(),
            }
        except Exception:  # noqa: BLE001 - 元素已销毁或 COM 调用失败
            return None

    def click(self, node: ControlNode) -> None:
        # 优先走 UIA InvokePattern：不依赖窗口是否在前台、是否被别的窗口遮挡。
        # 计算器、设置这类 UWP 按钮被遮挡时物理点击会落到上面的窗口上，
        # 调用方还以为点成功了。没有 Invoke 的控件（自绘、列表项等）再退物理点击。
        try:
            node.handle.iface_invoke.Invoke()
            return
        except Exception:  # noqa: BLE001 - 没有 InvokePattern 就退化成鼠标点击
            pass
        node.handle.click_input()

    def click_at(self, x: int, y: int) -> None:
        import pywinauto.mouse as mouse

        mouse.click(button="left", coords=(int(x), int(y)))

    def set_value(self, node: ControlNode, text: str) -> bool:
        try:
            node.handle.iface_value.SetValue(text)
            return True
        except Exception:
            return False

    def read_value(self, node: ControlNode) -> str | None:
        try:
            return str(node.handle.iface_value.CurrentValue)
        except Exception:
            pass
        # 自绘文本控件（Windows Terminal、RichEdit 等）只有 TextPattern，
        # ValuePattern 不可用；少了这一步就只能退化成整窗快照。
        try:
            text = node.handle.iface_text.DocumentRange.GetText(-1)
            if text:
                return str(text)
        except Exception:
            pass
        try:
            texts = [n for n in node.handle.texts() if n]
            if texts:
                return " ".join(texts)
        except Exception:
            pass
        # 容器类控件（List / StatusBar / Table）自身没有文本，内容都在子项里。
        try:
            collected: list[str] = []
            for child in node.walk():
                if child is node:
                    continue
                for text in child.handle.texts() or []:
                    if text and text not in collected:
                        collected.append(str(text))
            if collected:
                return "\n".join(collected)
        except Exception:
            pass
        return None

    def focus(self, node: ControlNode) -> None:
        node.handle.set_focus()

    def type_text(self, node: ControlNode, text: str) -> None:
        import pywinauto.keyboard as keyboard

        keyboard.send_keys(
            escape_literal_text(text),
            with_spaces=True,
            with_tabs=True,
            with_newlines=True,
        )

    def send_keys(self, node: ControlNode, keys: str) -> None:
        """Send an already-normalised key chord (see :func:`normalize_keys`)."""
        import pywinauto.keyboard as keyboard

        keyboard.send_keys(keys)

    def window_text_snapshot(self, node: ControlNode) -> str:
        """Return the window's textual content (not its title)."""
        target = _find_text_target(node)
        if target is not None:
            value = self.read_value(target)
            if value is not None:
                return value
        texts: list[str] = []
        for item in node.walk():
            try:
                for text in item.handle.texts():
                    if text and text not in texts:
                        texts.append(str(text))
            except Exception:
                continue
        return "\n".join(texts)

    def find_text_target(self, node: ControlNode) -> ControlNode | None:
        return _find_text_target(node)

    def has_focus(self, node: ControlNode) -> bool:
        try:
            return bool(node.handle.has_keyboard_focus())
        except Exception:
            return False

    def force_foreground(self, node: ControlNode) -> bool:
        return _force_foreground(node)


# --------------------------------------------------------------------------
# uiautomation fallback backend
# --------------------------------------------------------------------------


class UiautomationBackend:
    """Fallback backend built on the ``uiautomation`` package."""

    name = "uiautomation"

    def __init__(self, timeouts: TimeoutsConfig) -> None:
        self.timeouts = timeouts
        self._auto: Any = None
        self._configure()

    def _module(self) -> Any:
        if self._auto is None:
            import uiautomation as auto

            auto.SetGlobalSearchTimeout(self.timeouts.search_timeout_ms / 1000.0)
            self._auto = auto
        return self._auto

    def _configure(self) -> None:
        try:
            self._module()
        except Exception:  # pragma: no cover
            pass

    @staticmethod
    def _node(control: Any) -> ControlNode:
        try:
            r = control.BoundingRectangle
            rect = Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:
            rect = EMPTY_RECT
        try:
            enabled = bool(control.IsEnabled)
        except Exception:
            enabled = True
        try:
            is_password = bool(control.IsPassword)
        except Exception:
            is_password = False
        return ControlNode(
            control_type=str(control.ControlTypeName or ""),
            name=str(control.Name or ""),
            automation_id=str(control.AutomationId or ""),
            class_name=str(control.ClassName or ""),
            rect=rect,
            enabled=enabled,
            is_password=is_password,
            handle=control,
        )

    def list_windows(self) -> list[ControlNode]:
        auto = self._module()
        root = auto.GetRootControl()
        return [self._node(child) for child in root.GetChildren()]

    def load_children(
        self, node: ControlNode, *, max_depth: int, max_children: int = 0
    ) -> None:
        if node.handle is None or max_depth <= 0:
            return
        children: list[ControlNode] = []
        # 同 pywinauto 后端：TreeWalker 逐个子节点取，绝不 GetChildren() 全量。
        try:
            child = node.handle.GetFirstChildControl()
            while child is not None:
                if max_children > 0 and len(children) >= max_children:
                    node.truncated = True
                    break
                try:
                    children.append(self._node(child))
                except Exception:
                    pass
                child = child.GetNextSiblingControl()
        except Exception:
            node.children = children
            return
        node.children = children
        for item in children:
            self.load_children(
                item, max_depth=max_depth - 1, max_children=max_children
            )

    def click(self, node: ControlNode) -> None:
        # 同 pywinauto 后端：先试 InvokePattern（不要求前台、不怕遮挡），
        # 老式 Win32 控件没有该 Pattern 时再退化成物理点击。
        auto = self._module()
        try:
            pattern = node.handle.GetPattern(auto.PatternId.InvokePattern)
        except Exception:  # noqa: BLE001 - 取 Pattern 失败视作不支持
            pattern = None
        if pattern is not None:
            try:
                pattern.Invoke()
                return
            except Exception:  # noqa: BLE001 - Invoke 失败再退鼠标点击
                pass
        node.handle.Click(simulateMove=False, waitTime=0.05)

    def click_at(self, x: int, y: int) -> None:
        auto = self._module()
        auto.Click(int(x), int(y), waitTime=0.05)

    def set_value(self, node: ControlNode, text: str) -> bool:
        auto = self._module()
        try:
            pattern = node.handle.GetPattern(auto.PatternId.ValuePattern)
            if pattern is None:
                return False
            pattern.SetValue(text)
            return True
        except Exception:
            return False

    def read_value(self, node: ControlNode) -> str | None:
        auto = self._module()
        try:
            pattern = node.handle.GetPattern(auto.PatternId.ValuePattern)
            if pattern is not None:
                return str(pattern.Value)
        except Exception:
            pass
        try:
            pattern = node.handle.GetPattern(auto.PatternId.TextPattern)
            if pattern is not None:
                return str(pattern.DocumentRange.GetText(-1))
        except Exception:
            pass
        # 容器类控件（List / StatusBar / Table）自身没有文本，内容都在子项里。
        try:
            collected: list[str] = []
            for child in node.walk():
                if child is node:
                    continue
                name = str(getattr(child.handle, "Name", "") or "")
                if name and name not in collected:
                    collected.append(name)
            if collected:
                return "\n".join(collected)
        except Exception:
            pass
        return None

    def focus(self, node: ControlNode) -> None:
        node.handle.SetFocus()

    def type_text(self, node: ControlNode, text: str) -> None:
        node.handle.SendKeys(escape_literal_text(text), interval=0.0, waitTime=0.05)

    def send_keys(self, node: ControlNode, keys: str) -> None:
        """Send an already-normalised key chord (see :func:`normalize_keys`)."""
        import uiautomation as auto

        text = keys
        # pywinauto writes modifiers as ^ % +; uiautomation wants {Ctrl}{Alt}{Shift}.
        modifiers = ""
        while text[:1] in ("^", "%", "+"):
            modifiers += {
                "^": "{Ctrl}",
                "%": "{Alt}",
                "+": "{Shift}",
            }[text[0]]
            text = text[1:]
        if text.startswith("{") and text.endswith("}"):
            body = text[1:-1]
            if len(body) > 1:
                body = body.capitalize()
        else:
            body = text
        auto.SendKeys(f"{modifiers}{body}", interval=0.0, waitTime=0.05)

    def window_text_snapshot(self, node: ControlNode) -> str:
        """Return the window's textual content (not its title)."""
        target = _find_text_target(node)
        if target is not None:
            value = self.read_value(target)
            if value is not None:
                return value
        texts: list[str] = []
        for item in node.walk():
            text = str(getattr(item.handle, "Name", "") or "")
            if text and text not in texts:
                texts.append(text)
        return "\n".join(texts)

    def find_text_target(self, node: ControlNode) -> ControlNode | None:
        return _find_text_target(node)

    def has_focus(self, node: ControlNode) -> bool:
        try:
            return bool(node.handle.HasKeyboardFocus)
        except Exception:
            return False

    def force_foreground(self, node: ControlNode) -> bool:
        return _force_foreground(node)


def select_backend(config: Config) -> UiaBackend:
    """Pick the best available backend: pywinauto first, then uiautomation."""
    try:
        import pywinauto  # noqa: F401

        return PywinautoBackend(config.timeouts)
    except ImportError:
        pass
    try:
        import uiautomation  # noqa: F401

        return UiautomationBackend(config.timeouts)
    except ImportError as exc:
        raise BackendUnavailableError(
            "缺少 UI Automation 后端，请执行 pip install pywinauto（或 uiautomation）"
        ) from exc


# --------------------------------------------------------------------------
# High level client
# --------------------------------------------------------------------------


@dataclass
class _CachedLocate:
    """一条定位缓存：命中前必须再做一次活体校验才允许使用。"""

    root: ControlNode
    node: ControlNode
    located_by: str
    root_runtime_id: tuple[int, ...]
    node_runtime_id: tuple[int, ...]
    node_pid: int | None
    node_name: str
    node_automation_id: str
    node_control_type: str
    node_class_name: str
    created: float


class _LocateCache:
    """把「窗口 + 选择器 → 控件」的定位结果记住，省掉整棵树的重枚举。

    缓存**永远只是加速**，不是权威：命中后先 ``backend.probe`` 做一次廉价
    活体校验（只读 COM 属性，约 1-3ms），runtime_id / 进程 / 四个身份字段
    全部对得上才使用；任何一项对不上就丢掉条目、回退到全量枚举。

    没有 runtime_id 的元素直接不入缓存——UIA 的 runtime id 是元素在本次
    桌面会话里的唯一标识，缺了它就只能靠 name 类字段猜，猜错就会点到别的
    控件上，那是本模块绝不允许发生的事。
    """

    def __init__(self, config: CacheConfig) -> None:
        self.config = config
        self._entries: OrderedDict[tuple, _CachedLocate] = OrderedDict()
        self._windows: OrderedDict[tuple, tuple[ControlNode, tuple[int, ...], float]] = (
            OrderedDict()
        )
        self.hits = 0
        self.misses = 0
        self.stale = 0
        self.window_hits = 0
        self.window_misses = 0

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled) and self.config.max_entries > 0

    def __len__(self) -> int:
        return len(self._entries)

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "entries": len(self._entries),
            "windows": len(self._windows),
            "hits": self.hits,
            "misses": self.misses,
            "stale": self.stale,
            "window_hits": self.window_hits,
            "window_misses": self.window_misses,
        }

    def clear(self) -> None:
        self._entries.clear()
        self._windows.clear()

    # -- 窗口根节点：一次 list_windows 约 120ms，重复定位时没必要再付 ----------
    def get_window(self, key: tuple) -> tuple[ControlNode, tuple[int, ...]] | None:
        if not self.enabled:
            return None
        item = self._windows.get(key)
        if item is None:
            self.window_misses += 1
            return None
        root, runtime_id, created = item
        ttl = self.config.ttl_ms
        if ttl > 0 and (time.monotonic() - created) * 1000.0 > ttl:
            self._windows.pop(key, None)
            self.window_misses += 1
            self.stale += 1
            return None
        self._windows.move_to_end(key)
        return root, runtime_id

    def put_window(
        self, key: tuple, root: ControlNode, runtime_id: tuple[int, ...]
    ) -> None:
        if not self.enabled:
            return
        self._windows[key] = (root, runtime_id, time.monotonic())
        self._windows.move_to_end(key)
        while len(self._windows) > self.config.max_entries:
            self._windows.popitem(last=False)

    def drop_window(self, key: tuple) -> None:
        if self._windows.pop(key, None) is not None:
            self.stale += 1

    def get(self, key: tuple) -> _CachedLocate | None:
        if not self.enabled:
            return None
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        ttl = self.config.ttl_ms
        if ttl > 0 and (time.monotonic() - entry.created) * 1000.0 > ttl:
            # 过期不等于失效，但为了「宁可慢也不点错」这里直接放弃，
            # 让调用方重走一次树并把新结果写回来。
            self._entries.pop(key, None)
            self.misses += 1
            self.stale += 1
            return None
        self._entries.move_to_end(key)
        return entry

    def put(self, key: tuple, entry: _CachedLocate) -> None:
        if not self.enabled:
            return
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > self.config.max_entries:
            self._entries.popitem(last=False)

    def drop(self, key: tuple) -> None:
        if self._entries.pop(key, None) is not None:
            self.stale += 1


def _selector_signature(
    *,
    name: str | None,
    automation_id: str | None,
    control_type: str | None,
    class_name: str | None,
    index: int,
    path: Sequence[dict] | None,
    require: bool,
) -> tuple:
    return (
        None if name is None else str(name),
        None if automation_id is None else str(automation_id),
        None if control_type is None else str(control_type),
        None if class_name is None else str(class_name),
        int(index),
        tuple(
            (
                str((level or {}).get("control_type") or "").lower(),
                int((level or {}).get("index") or 0),
            )
            for level in (path or ())
        ),
        bool(require),
    )


class UiaClient:
    """Pure-layer façade: locate, click, type, read — all guarded."""

    def __init__(
        self,
        config: Config,
        *,
        backend: UiaBackend | None = None,
        humanize: Humanize | None = None,
        mover: MouseMover | None = None,
    ) -> None:
        self.config = config
        self.backend = backend if backend is not None else select_backend(config)
        self.humanize = humanize or Humanize(config=config.humanize)
        if mover is not None:
            self.humanize.mover = mover
        self._worker = _GuardedWorker(config.timeouts.com_timeout_ms / 1000.0)
        self._locate_cache = _LocateCache(config.cache)

    # -- plumbing ---------------------------------------------------------

    def _call(self, fn: Callable[[], Any]) -> Any:
        return self._worker.call(fn)

    def _find_window(self, window: str, *, pid: int | None = None) -> ControlNode:
        return self._find_window_once(window, pid=pid)

    def _find_window_resilient(
        self,
        window: str,
        *,
        pid: int | None = None,
        attempts: int | None = None,
        retry_delay: float | None = None,
    ) -> ControlNode:
        """把窗口枚举抖动吞一次再报错。

        UIA 枚举偶发会出现“窗口刚被列出又瞬间枚举不到”的情况（应用切前台、
        标签页重建、进程刚启动）。第一次失败后短暂等待再试一次，仍然找不到
        才抛 WINDOW_NOT_FOUND，避免把瞬态问题直接暴露给 agent。

        ``UIA_TIMEOUT`` 也重试一次：超时后 ``_GuardedWorker`` 会把卡住的那条
        线程退役，第二次调用走的是全新线程，所以重试是有意义的而不是干等。
        """
        total = WINDOW_LOOKUP_ATTEMPTS if attempts is None else attempts
        delay = WINDOW_LOOKUP_RETRY_DELAY_S if retry_delay is None else retry_delay
        total = max(1, total)
        last: WindowNotFoundError | None = None
        for attempt in range(total):
            try:
                return self._find_window_once(window, pid=pid)
            except WindowNotFoundError as exc:
                last = exc
                if attempt + 1 >= total:
                    break
                time.sleep(delay)
            except UiaTimeoutError:
                if attempt + 1 >= total:
                    raise
                time.sleep(delay)
        assert last is not None
        raise last

    def _find_window_once(self, window: str, *, pid: int | None = None) -> ControlNode:
        """按调用方给的约束挑唯一窗口，绝不在约束之外兜底。

        语义（与 CLI 的 ``--window`` / ``--pid`` 文案一致）：

        * 两者都给：pid 先收窄，标题再在子集里匹配，两者都必须满足；
        * 只给 pid：在该进程的窗口里选，命中多个就抛 ``WINDOW_AMBIGUOUS``
          让调用方消歧——桌面软件同名窗口很常见，随便挑一个会操作错窗口；
        * 只给标题：在全部窗口里按标题匹配（旧的单约束用法）；
        * 都不给：抛 ``WINDOW_NOT_FOUND``，由上层决定要不要退回前台窗口。
        """
        windows = self._call(self.backend.list_windows)
        if not windows:
            raise WindowNotFoundError("未枚举到任何顶层窗口")
        needle = window.strip() if window else ""
        # pid 是硬约束而不是兜底：先收窄，后面的标题匹配只在子集里进行。
        if pid is not None:
            scoped = [
                node
                for node in windows
                if _node_pid(self.backend, node) == pid
            ]
            if not scoped:
                titles = ", ".join(repr(node.name) for node in windows[:8])
                raise WindowNotFoundError(
                    f"未找到 pid={pid} 的窗口；当前可用窗口: {titles}"
                )
        else:
            scoped = list(windows)

        if not needle:
            if pid is None:
                raise WindowNotFoundError(
                    "未指定窗口标题或 pid：请用 --window / --pid 指定目标窗口"
                )
            if len(scoped) > 1:
                titles = ", ".join(repr(node.name) for node in scoped[:8])
                raise WindowAmbiguousError(
                    f"pid={pid} 匹配到 {len(scoped)} 个窗口（{titles}），"
                    "请同时用 --window 指定标题"
                )
            return scoped[0]

        for node in scoped:
            if node.name == window:
                return node
        lowered = needle.lower()
        fuzzy = [node for node in scoped if node.name and lowered in node.name.lower()]
        if fuzzy:
            return fuzzy[0]
        if pid is not None:
            titles = ", ".join(repr(node.name) for node in scoped[:8]) or "无"
            raise WindowNotFoundError(
                f"pid={pid} 的子窗口里未找到标题包含 {window!r} 的窗口；"
                f"该进程的窗口: {titles}"
            )
        titles = ", ".join(repr(node.name) for node in windows[:8])
        raise WindowNotFoundError(
            f"未找到标题包含 {window!r} 的窗口；当前可用窗口: {titles}"
        )

    def _walk_window(
        self, window: str, *, pid: int | None = None, depth: int | None = None
    ) -> ControlNode:
        root = self._find_window_resilient(window, pid=pid)
        return self._load_tree(root, depth=depth)

    def _load_tree(self, root: ControlNode, *, depth: int | None = None) -> ControlNode:
        """把整棵控件树枚举进 ``root.children``（秒级，缓存未命中时才会走）。"""
        limit = self.config.locate.search_depth if depth is None else depth
        max_children = self.config.tree.max_children
        self._call(
            lambda: self.backend.load_children(
                root, max_depth=limit, max_children=max_children
            )
        )
        return root

    def _find_window_cached(
        self, window: str, *, pid: int | None = None
    ) -> ControlNode:
        """``_find_window_resilient`` 的缓存版。

        枚举顶层窗口本身就要 100-150ms（``list_windows`` 是全桌面 FindAll），
        高频回放时这笔开销和控件定位一样值得省。窗口缓存的键是调用方给的
        约束本身，命中后同样要 ``probe`` 确认那个顶层窗口还在。

        校验不通过时**必须**丢掉缓存重枚举：窗口被关掉重开、或者同名窗口
        换了一个，都靠这一步拦下来。
        """
        cache = self._locate_cache
        if not cache.enabled:
            return self._find_window_resilient(window, pid=pid)
        key = (window, pid)
        cached = cache.get_window(key)
        if cached is not None:
            root, runtime_id = cached
            probe = self._probe(root)
            if (
                probe is not None
                and tuple(int(item) for item in (probe.get("runtime_id") or ()))
                == runtime_id
            ):
                cache.window_hits += 1
                return root
            cache.drop_window(key)
        root = self._find_window_resilient(window, pid=pid)
        probe = self._probe(root)
        if probe is not None:
            runtime_id = tuple(int(item) for item in (probe.get("runtime_id") or ()))
            if runtime_id:
                cache.put_window(key, root, runtime_id)
        return root

    def _probe(self, node: ControlNode) -> dict[str, Any] | None:
        try:
            return self._call(lambda: self.backend.probe(node))
        except Exception:  # noqa: BLE001 - 探活失败一律当「不在了」处理
            return None

    def _visible(self, node: ControlNode) -> Iterable[ControlNode]:
        for item in node.walk():
            if not item.enabled and not self.config.inspect.include_disabled:
                continue
            yield item

    def _children_of(self, node: ControlNode) -> list[ControlNode]:
        """按 ``include_disabled`` 过滤后的直接子节点。"""
        include = self.config.inspect.include_disabled
        return [child for child in node.children if include or child.enabled]

    def _match_by_path(
        self, root: ControlNode, path: list[dict]
    ) -> ControlNode | None:
        """按父链逐步下降：每层用 control_type + 同类型序号选子节点。"""
        node = root
        for level in path:
            control_type = str((level or {}).get("control_type") or "").lower()
            position = int((level or {}).get("index") or 0)
            children = [
                child
                for child in self._children_of(node)
                if not control_type or child.control_type.lower() == control_type
            ]
            if position < 0 or position >= len(children):
                return None
            node = children[position]
        return node

    def locate(
        self,
        root: ControlNode,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        path: list[dict] | None = None,
    ) -> tuple[ControlNode, str]:
        """Locate a descendant, cascading through selector tiers.

        档位顺序：automation_id → name(+control_type+class_name) → 父链 path → 全字段严格匹配。
        返回的第二个值是**实际命中的档位**，调用方可以把它报告给用户/写进 adapter 回放结果。
        """
        order = _ordered_priority(
            self.config.locate,
            name=name,
            automation_id=automation_id,
        )
        if not any([name, automation_id, control_type, class_name, path]):
            raise ControlNotFoundError("必须提供 name 或 automation_id 之一用于定位")
        candidates = list(self._visible(root))
        for field_name in order:
            if field_name == "automation_id":
                matched = [
                    n for n in candidates if n.matches(
                        automation_id=automation_id,
                        control_type=control_type,
                        class_name=class_name,
                    )
                ]
            elif field_name == "name":
                matched = [
                    n for n in candidates if n.matches(
                        name=name,
                        control_type=control_type,
                        class_name=class_name,
                    )
                ]
            else:  # pragma: no cover - priority values are validated
                matched = []
            if matched:
                if index < 0 or index >= len(matched):
                    raise ControlNotFoundError(
                        f"匹配到 {len(matched)} 个控件，index={index} 越界"
                    )
                return matched[index], field_name

        # 第三档：父链路径（name 档失配时的备选维度，例如标题随用户输入变化的控件）
        if path:
            resolved = self._match_by_path(root, path)
            if resolved is not None:
                return resolved, "path"

        strict = [
            n
            for n in candidates
            if n.matches(
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
            )
        ]
        if not strict:
            raise ControlNotFoundError(
                f"未找到控件 name={name!r} automation_id={automation_id!r}"
            )
        if index < 0 or index >= len(strict):
            raise ControlNotFoundError(
                f"匹配到 {len(strict)} 个控件，index={index} 越界"
            )
        return strict[index], "all"

    # -- public API -------------------------------------------------------

    def list_windows(self) -> list[dict]:
        nodes = self._call(self.backend.list_windows)
        result = []
        seen: set[tuple] = set()
        for node in nodes:
            rect = node.rect
            pid = _node_pid(self.backend, node)
            # UWP/WinUI 应用的 ApplicationFrameWindow 会重复出现同一窗口
            # （宿主窗口 + 内容窗口），按 (pid, 标题, 类名, 矩形) 去重。
            # 标题要进 key：同一进程的多个资源管理器标签页矩形相同但标题不同。
            key = (
                pid,
                node.name,
                node.class_name,
                rect.left,
                rect.top,
                rect.right,
                rect.bottom,
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "title": node.name,
                    "pid": pid,
                    "class_name": node.class_name,
                    "control_type": node.control_type,
                    "rect": rect.to_dict(),
                    "enabled": node.enabled,
                }
            )
        return result

    def inspect_window(
        self,
        window: str,
        *,
        pid: int | None = None,
        max_depth: int | None = None,
        include_disabled: bool | None = None,
    ) -> dict:
        depth = self.config.inspect.max_depth if max_depth is None else max_depth
        include = (
            self.config.inspect.include_disabled
            if include_disabled is None
            else include_disabled
        )
        root = self._find_window_resilient(window, pid=pid)
        max_children = self.config.tree.max_children
        self._call(
            lambda: self.backend.load_children(
                root, max_depth=depth, max_children=max_children
            )
        )

        def prune(node: ControlNode, remaining: int) -> ControlNode:
            clone = ControlNode(
                control_type=node.control_type,
                name=node.name,
                automation_id=node.automation_id,
                class_name=node.class_name,
                rect=node.rect,
                enabled=node.enabled,
                # 密码标记必须跟着快照走：录制器靠它决定"这份文本永远不落盘"
                is_password=node.is_password,
                truncated=node.truncated,
            )
            if remaining <= 0:
                return clone
            clone.children = [
                prune(child, remaining - 1)
                for child in node.children
                if include or child.enabled
            ]
            return clone

        tree = prune(root, depth)
        return {
            "window": tree.to_dict(max_depth=None),
            "backend": getattr(self.backend, "name", "unknown"),
            "max_depth": depth,
            "include_disabled": include,
        }

    def _resolve_target(
        self,
        root: ControlNode,
        *,
        name: str | None,
        automation_id: str | None,
        control_type: str | None,
        class_name: str | None,
        index: int,
        require: bool = True,
        path: list[dict] | None = None,
    ) -> tuple[ControlNode, str]:
        """Locate a control; with no locator fall back to the window's text surface."""
        if any([name, automation_id, control_type, class_name, path]):
            return self.locate(
                root,
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
                index=index,
                path=path,
            )
        target = self._call(lambda: self.backend.find_text_target(root))
        if target is None:
            if require:
                raise ControlNotFoundError(
                    "窗口内未找到可输入的文本控件，请显式指定 name 或 automation_id"
                )
            return root, "window"
        return target, "auto_text_control"

    # -- locate with cache -------------------------------------------------

    def _cache_key(
        self,
        window: ControlNode,
        *,
        name: str | None,
        automation_id: str | None,
        control_type: str | None,
        class_name: str | None,
        index: int,
        path: list[dict] | None,
        require: bool,
    ) -> tuple:
        return (
            window.name,
            _node_pid(self.backend, window),
            _selector_signature(
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
                index=index,
                path=path,
                require=require,
            ),
        )

    def _probe_matches(self, entry: _CachedLocate) -> bool:
        """活体校验：只读少量 COM 属性，确认缓存里那个元素还是原来那个。"""
        try:
            probe = self._call(lambda: self.backend.probe(entry.node))
        except Exception:  # noqa: BLE001 - 校验失败一律当陈旧处理
            return False
        if not probe:
            return False
        runtime_id = tuple(int(item) for item in (probe.get("runtime_id") or ()))
        if not runtime_id or not entry.node_runtime_id:
            return False
        if runtime_id != entry.node_runtime_id:
            return False

        def _as_pid(value: Any) -> int | None:
            if value is None or value == "":
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return -1  # 无法判定 → 当作不匹配
        if _as_pid(probe.get("process_id")) != entry.node_pid:
            return False
        return (
            str(probe.get("name") or "") == entry.node_name
            and str(probe.get("automation_id") or "") == entry.node_automation_id
            and str(probe.get("control_type") or "") == entry.node_control_type
            and str(probe.get("class_name") or "") == entry.node_class_name
        )

    def _resolve_cached(
        self,
        window: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        require: bool = True,
        path: list[dict] | None = None,
    ) -> tuple[ControlNode, ControlNode, str]:
        """定位一个控件，返回 ``(窗口根节点, 目标控件, 命中档位)``。

        命中缓存时不会重走整棵控件树（那是秒级的开销），但代价是把「找」
        换成了「认」——所以必须先 ``probe`` 做活体校验，任何一项对不上就
        丢掉条目老老实实重枚举。**宁可慢，也不许点到别的控件上。**
        """
        cache = self._locate_cache
        root = self._find_window_cached(window, pid=pid)
        if cache.enabled:
            key = self._cache_key(
                root,
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
                index=index,
                path=path,
                require=require,
            )
            entry = cache.get(key)
            if entry is not None:
                if self._probe_matches(entry):
                    cache.hits += 1
                    return root, entry.node, entry.located_by
                cache.drop(key)
        root = self._load_tree(root)
        node, located_by = self._resolve_target(
            root,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            require=require,
            path=path,
        )
        if cache.enabled:
            self._remember(key=None, root=root, node=node, located_by=located_by,
                           name=name, automation_id=automation_id,
                           control_type=control_type, class_name=class_name,
                           index=index, path=path, require=require, pid=pid)
        return root, node, located_by

    def _remember(
        self,
        *,
        key: tuple | None,
        root: ControlNode,
        node: ControlNode,
        located_by: str,
        name: str | None,
        automation_id: str | None,
        control_type: str | None,
        class_name: str | None,
        index: int,
        path: list[dict] | None,
        require: bool,
        pid: int | None,
    ) -> None:
        cache = self._locate_cache
        if not cache.enabled or node is root:
            # 目标就是窗口本身（auto_text_control 兜底到 root）时无处可存：
            # root 带着整棵树，缓存它既占内存又没意义。
            return
        resolved_key = key or self._cache_key(
            root,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            path=path,
            require=require,
        )
        try:
            probe = self._call(lambda: self.backend.probe(node))
        except Exception:  # noqa: BLE001 - 拿不到身份就不缓存
            return
        if not probe:
            return
        runtime_id = tuple(int(item) for item in (probe.get("runtime_id") or ()))
        if not runtime_id:
            return
        root_probe = probe
        if root is not node:
            try:
                root_probe = self._call(lambda: self.backend.probe(root)) or {}
            except Exception:  # noqa: BLE001
                root_probe = {}
        cache.put(
            resolved_key,
            _CachedLocate(
                root=root,
                node=node,
                located_by=located_by,
                root_runtime_id=tuple(
                    int(item) for item in (root_probe.get("runtime_id") or ())
                ),
                node_runtime_id=runtime_id,
                node_pid=_node_pid(self.backend, node),
                node_name=str(probe.get("name") or ""),
                node_automation_id=str(probe.get("automation_id") or ""),
                node_control_type=str(probe.get("control_type") or ""),
                node_class_name=str(probe.get("class_name") or ""),
                created=time.monotonic(),
            ),
        )

    def click_control(
        self,
        window: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        force_coordinates: bool = False,
        path: list[dict] | None = None,
    ) -> dict:
        root, node, located_by = self._resolve_cached(
            window,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            pid=pid,
            path=path,
        )
        rect = node.rect
        result: dict[str, Any] = {
            "window": root.name,
            "control": {
                "name": node.name,
                "automation_id": node.automation_id,
                "control_type": node.control_type,
                "class_name": node.class_name,
                "rect": rect.to_dict(),
            },
            "located_by": located_by,
        }
        if not force_coordinates:
            try:
                self._call(lambda: self.backend.click(node))
                result["method"] = "uia"
                self.humanize.sleep_post_click()
                return result
            except Exception as exc:  # noqa: BLE001 - downgrade to coordinates
                result["uia_error"] = f"{type(exc).__name__}: {exc}"

        cx, cy = rect.center
        if rect.width == 0 and rect.height == 0:
            raise UiaError(
                "控件矩形为空，无法降级为坐标点击", code="EMPTY_RECT"
            )
        humanize_info = self.humanize.click(
            cx, cy, mover=self.humanize.mover
        )
        result["method"] = "coordinates"
        result["humanize"] = humanize_info
        return result

    def click_point(
        self,
        window: str,
        x: int,
        y: int,
        *,
        pid: int | None = None,
    ) -> dict:
        """在窗口内的绝对屏幕坐标上点击（录制器固化出的坐标回放用）。

        坐标来自录制时的控件矩形中心；应用改版、DPI 变化或窗口尺寸变化都会
        让点击落到错误的位置，因此这是一条「脆弱但能用」的兜底路径。
        """
        root = self._walk_window(window, pid=pid)
        try:
            self._call(lambda: self.backend.force_foreground(root))
            settle = self.config.humanize.focus_settle_ms
            if settle > 0:
                time.sleep(settle / 1000.0)
        except Exception:  # noqa: BLE001 - 置前失败仍尝试点击
            pass
        humanize_info = self.humanize.click(x, y, mover=self.humanize.mover)
        self.humanize.sleep_post_click()
        return {
            "window": root.name,
            "point": {"x": int(x), "y": int(y)},
            "method": "coordinates",
            "humanize": humanize_info,
        }

    def set_text(
        self,
        window: str,
        text: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        mode: str = "auto",
        path: list[dict] | None = None,
    ) -> dict:
        root, node, located_by = self._resolve_cached(
            window,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            pid=pid,
            path=path,
        )
        result: dict[str, Any] = {
            "window": root.name,
            "control": {
                "name": node.name,
                "automation_id": node.automation_id,
                "control_type": node.control_type,
                "class_name": node.class_name,
            },
            "located_by": located_by,
        }
        if mode in ("auto", "value"):
            if self._call(lambda: self.backend.set_value(node, text)):
                result["method"] = "value_pattern"
                return result
            if mode == "value":
                raise UiaError(
                    "控件不支持 ValuePattern", code="VALUE_PATTERN_UNAVAILABLE"
                )

        self._call(lambda: self.backend.force_foreground(root))
        settle = self.config.humanize.focus_settle_ms
        if settle > 0:
            time.sleep(settle / 1000.0)
        self._call(lambda: self.backend.focus(root))
        self._call(lambda: self.backend.focus(node))

        def type_one(chunk: str) -> None:
            self._call(lambda: self.backend.type_text(node, chunk))

        humanize_info = self.humanize.type_text(text, type_fn=type_one)
        result["method"] = "type"
        result["humanize"] = humanize_info
        typed = self._call(lambda: self.backend.read_value(node))
        if isinstance(typed, str):
            # 模拟键入依赖前台焦点，实测可能丢字符；能回读就如实核对。
            result["verified"] = text in typed
            if not result["verified"]:
                result["read_back"] = typed
                result["warning"] = (
                    "模拟键入后回读内容与目标文本不一致（前台焦点可能被抢占），"
                    "建议改用 mode=value"
                )
        if self._call(lambda: self.backend.has_focus(node)):
            result["focused"] = True
        else:
            # 焦点可能被目标程序夺走，逐字符键入会丢字（实测记事本首字符会丢）。
            result["focused"] = False
            result["warning"] = (
                "目标控件未获得键盘焦点，键入可能丢字符；"
                "建议改用 mode=value 或先 focus 窗口"
            )
        return result

    def read_value(
        self,
        window: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        snapshot: bool = False,
        path: list[dict] | None = None,
        max_rows: int = 0,
    ) -> dict:
        if snapshot or max_rows > 0:
            # snapshot / 按行读取都要整棵子树的物化结果（rows 来自 node.children），
            # 缓存里只有一个控件节点，走缓存会把 rows 读成空——所以这两条路径
            # 强制全量枚举，缓存只服务「单控件读写」。
            root = self._walk_window(window, pid=pid)
            if snapshot:
                return {
                    "window": root.name,
                    "source": "window_snapshot",
                    "value": self._call(
                        lambda: self.backend.window_text_snapshot(root)
                    ),
                }
            node, located_by = self._resolve_target(
                root,
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
                index=index,
                require=False,
                path=path,
            )
        else:
            root, node, located_by = self._resolve_cached(
                window,
                name=name,
                automation_id=automation_id,
                control_type=control_type,
                class_name=class_name,
                index=index,
                pid=pid,
                require=False,
                path=path,
            )
        rows = extract_rows(node, max_rows) if max_rows > 0 else []
        if rows:
            # 列表容器（List / Table / Tree）的 ValuePattern 只给表头或空串，
            # 真正的内容在行节点里。max_rows>0 时按行返回，value 仍给一份
            # 人读的拼接文本，保证只看 value 的调用方不被打断。
            return {
                "window": root.name,
                "source": "rows",
                "located_by": located_by,
                "control": {
                    "name": node.name,
                    "automation_id": node.automation_id,
                    "control_type": node.control_type,
                    "class_name": node.class_name,
                },
                "rows": rows,
                "row_count": len(rows),
                "value": "\n".join(" | ".join(row) for row in rows),
            }
        value = self._call(lambda: self.backend.read_value(node))
        if value is None:
            return {
                "window": root.name,
                "source": "window_snapshot",
                "located_by": located_by,
                "value": self._call(
                    lambda: self.backend.window_text_snapshot(root)
                ),
            }
        result = {
            "window": root.name,
            "source": "control",
            "located_by": located_by,
            "control": {
                "name": node.name,
                "automation_id": node.automation_id,
                "control_type": node.control_type,
                "class_name": node.class_name,
            },
            "value": value,
        }
        if max_rows > 0:
            result["row_count"] = 0
            result["rows"] = []
        return result

    def type_text(
        self,
        window: str,
        text: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        path: list[dict] | None = None,
    ) -> dict:
        """Type literal text into a window/control without key-chord parsing.

        Unlike :meth:`press_key`, ``+`` and ``^`` are ordinary characters here,
        so expressions such as ``12+34=`` reach programs that accept typed
        input (Windows Calculator is the canonical example).
        """
        if not str(text):
            raise UiaError("要键入的文本不能为空", code="INVALID_KEY")
        root, node, located_by = self._resolve_cached(
            window,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            pid=pid,
            require=False,
            path=path,
        )
        self._call(lambda: self.backend.force_foreground(root))
        settle = self.config.humanize.focus_settle_ms
        if settle > 0:
            time.sleep(settle / 1000.0)
        if node is not root:
            try:
                self._call(lambda: self.backend.focus(node))
            except Exception:  # noqa: BLE001 - focus is best effort
                pass
        self._call(lambda: self.backend.type_text(node, str(text)))
        self.humanize.sleep_post_click()
        result: dict[str, Any] = {
            "window": root.name,
            "text": str(text),
            "located_by": located_by,
            "method": "type",
        }
        if node is not root:
            result["control"] = {
                "name": node.name,
                "automation_id": node.automation_id,
                "control_type": node.control_type,
                "class_name": node.class_name,
            }
        return result


    def press_key(
        self,
        window: str,
        keys: str,
        *,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        class_name: str | None = None,
        index: int = 0,
        pid: int | None = None,
        path: list[dict] | None = None,
        repeat: int = 1,
        interval_ms: int = 0,
    ) -> dict:
        """Send a key chord (``ctrl+s``, ``enter``) to a window or control.

        Key input always goes to the foreground window, so the target is
        brought forward first — same guard as simulated typing.

        ``repeat`` sends the same chord several times (a file dialog that
        needs three ``tab`` presses, a list that scrolls by ``down``).
        ``interval_ms`` is the wait between repeats; ``0`` means "use the
        humanize typing delay", so the rhythm stays consistent with the rest
        of the run and can still be turned off globally through
        ``[humanize].enabled``.
        """
        if repeat < 1:
            raise UiaError("repeat 必须是 >= 1 的整数", code="INVALID_ARGUMENT")
        if interval_ms < 0:
            raise UiaError("interval_ms 不能为负数", code="INVALID_ARGUMENT")
        normalised = normalize_keys(keys)
        root, node, located_by = self._resolve_cached(
            window,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            class_name=class_name,
            index=index,
            pid=pid,
            require=False,
            path=path,
        )
        self._call(lambda: self.backend.force_foreground(root))
        settle = self.config.humanize.focus_settle_ms
        if settle > 0:
            time.sleep(settle / 1000.0)
        if node is not root:
            try:
                self._call(lambda: self.backend.focus(node))
            except Exception:  # noqa: BLE001 - focus is best effort
                pass
        for round_index in range(repeat):
            self._call(lambda: self.backend.send_keys(node, normalised))
            if round_index + 1 >= repeat:
                break
            if interval_ms > 0:
                time.sleep(interval_ms / 1000.0)
            else:
                # 没显式给间隔就沿用拟人化配置，和键盘键入同一套节奏；
                # humanize 关掉时这一步是 no-op，测试里不会多睡。
                self.humanize.typing_delay()
        self.humanize.sleep_post_click()
        result: dict[str, Any] = {
            "window": root.name,
            "keys": str(keys),
            "normalized": normalised,
            "repeat": repeat,
            "interval_ms": interval_ms,
            "located_by": located_by,
            "method": "keys",
        }
        if node is not root:
            result["control"] = {
                "name": node.name,
                "automation_id": node.automation_id,
                "control_type": node.control_type,
                "class_name": node.class_name,
            }
        return result


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


_TEXT_CONTROL_TYPES = ("document", "edit", "textbox", "text")

#: Named keys accepted by :func:`normalize_keys`, mapped to pywinauto syntax.
_KEY_ALIASES = {
    "enter": "{ENTER}",
    "return": "{ENTER}",
    "tab": "{TAB}",
    "esc": "{ESC}",
    "escape": "{ESC}",
    "space": "{SPACE}",
    "backspace": "{BACKSPACE}",
    "delete": "{DELETE}",
    "del": "{DELETE}",
    "insert": "{INSERT}",
    "home": "{HOME}",
    "end": "{END}",
    "pageup": "{PGUP}",
    "pagedown": "{PGDN}",
    "pgup": "{PGUP}",
    "pgdn": "{PGDN}",
    "up": "{UP}",
    "down": "{DOWN}",
    "left": "{LEFT}",
    "right": "{RIGHT}",
    "win": "{VK_LWIN}",
}

_MODIFIER_PREFIX = {"ctrl": "^", "control": "^", "alt": "%", "shift": "+"}


#: Characters both pywinauto and uiautomation treat as key syntax rather than
#: literal text; they must be wrapped as ``{x}`` before simulated typing.
_ESCAPE_CHARS = "+^%~(){}[]"


def escape_literal_text(text: str) -> str:
    """Escape ``+ ^ % ~ ( ) { } [ ]`` so ``text`` arrives as typed characters.

    Both backends feed simulated input through a .NET ``SendKeys``-style parser,
    so a literal ``12+34=`` would otherwise press the Shift modifier instead of
    the ``+`` key.
    """
    return "".join("{" + char + "}" if char in _ESCAPE_CHARS else char for char in text)


def normalize_keys(keys: str) -> str:
    """Translate ``ctrl+s`` / ``enter`` / ``alt+f4`` into pywinauto key syntax.

    Accepts the lowercase, human-readable form adapters use in ``press_key``
    steps and returns the ``^s`` / ``{ENTER}`` / ``%{F4}`` form pywinauto wants.
    A plain string without ``+`` that is already pywinauto syntax is passed
    through untouched.
    """
    text = str(keys or "").strip()
    if not text:
        raise UiaError("按键不能为空", code="INVALID_KEY")

    if "+" not in text:
        key = text.lower()
        if key in _KEY_ALIASES:
            return _KEY_ALIASES[key]
        if len(text) == 1:
            return text
        if key.startswith("f") and key[1:].isdigit():
            return "{" + key.upper() + "}"
        return text  # assume the caller already wrote pywinauto syntax

    parts = [part.strip().lower() for part in text.split("+") if part.strip()]
    if not parts:
        raise UiaError("按键不能为空", code="INVALID_KEY")
    *modifiers, final = parts
    prefix = ""
    for modifier in modifiers:
        if modifier not in _MODIFIER_PREFIX:
            raise UiaError(
                f"不支持的修饰键 {modifier!r}，可用 ctrl / alt / shift",
                code="INVALID_KEY",
            )
        prefix += _MODIFIER_PREFIX[modifier]
    if final in _KEY_ALIASES:
        body = _KEY_ALIASES[final]
    elif len(final) == 1:
        body = final
    elif final.startswith("f") and final[1:].isdigit():
        body = "{" + final.upper() + "}"
    else:
        raise UiaError(f"不支持的按键 {final!r}", code="INVALID_KEY")
    return prefix + body



def _force_foreground(node: ControlNode) -> bool:
    """Robustly bring ``node``'s top-level window to the foreground.

    ``SetForegroundWindow`` refuses to act unless the caller owns the current
    foreground window, so we temporarily attach our input queue to the current
    foreground thread.  Without this, simulated typing silently loses characters.
    """
    handle = node.handle
    hwnd = None
    for candidate in ("handle", "hwnd"):
        value = getattr(handle, candidate, None)
        if isinstance(value, int) and value:
            hwnd = value
            break
    if hwnd is None:
        try:
            hwnd = int(node.handle.wrapper_object().handle)  # pragma: no cover
        except Exception:
            return False
    try:
        import win32api
        import win32con
        import win32gui
        import win32process
    except ImportError:  # pragma: no cover - pywin32 missing
        return False
    try:
        foreground = win32gui.GetForegroundWindow()
        if foreground == hwnd:
            return True
        current = win32api.GetCurrentThreadId()
        target = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        if target and target != current:
            win32process.AttachThreadInput(target, current, True)
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if target and target != current:
                win32process.AttachThreadInput(target, current, False)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _find_text_target(node: ControlNode) -> ControlNode | None:
    """Pick the most plausible text surface inside a window.

    Preference: Document > Edit/TextBox > any node exposing a value pattern.
    Editable-looking controls that are disabled are skipped.
    """
    for wanted in ("document", "edit", "textbox", "text"):
        for item in node.walk():
            if item is node or not item.enabled:
                continue
            if item.control_type.lower() == wanted:
                return item
    return None


def _node_pid(backend: UiaBackend, node: ControlNode) -> int | None:
    handle = node.handle
    if handle is None:
        return None
    for attr in ("process_id",):
        getter = getattr(handle, attr, None)
        if getter is None:
            continue
        try:
            value = getter() if callable(getter) else getter
            return int(value)
        except Exception:
            continue
    try:
        return int(handle.ProcessId)
    except Exception:
        return None


def _ordered_priority(
    locate: LocateConfig,
    *,
    name: str | None,
    automation_id: str | None,
) -> Sequence[str]:
    order = []
    for field_name in locate.priority:
        if field_name == "automation_id" and automation_id:
            order.append("automation_id")
        elif field_name == "name" and name:
            order.append("name")
    return tuple(order)
