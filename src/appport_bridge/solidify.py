"""声明式固化层：把 UIA 原语固化成软件专属的语义工具。

模型（LLM）只看见 ``adapter`` 里声明的高层工具，例如 ``write_note(text)``；
底层 UIA 原语（click / set_text / read_value / press_key）降级为内部引擎，
由本模块按 ``steps`` 顺序执行。这样同一个软件的操作路径只写一次、可复用、
可校验，也不再要求模型自己猜控件名。

Adapter 文件（YAML 或 JSON）结构::

    adapter:
      name: notepad
      version: "1.0"
      description: Windows 记事本
      target:
        window_title_contains: Notepad     # 三选一/多选，至少一种
        window_class: Notepad
        pid: null
    tools:
      - name: write_note
        description: 把一段文字写进记事本正文
        params:
          - {name: text, type: str, description: 正文, required: true, default: null}
        returns: {type: json, description: 写入后的控件信息}
        steps:
          - action: set_text
            locate: {control_type: Document}
            text: "{{text}}"
          - action: read_value
            locate: {control_type: Document}
            as: readback

Step 的 ``action`` 取值：``click`` / ``set_text`` / ``read_value`` /
``press_key`` / ``type_text`` / ``wait`` / ``inspect_window`` / ``list_windows``。
``press_key`` 走按键语法（``ctrl+s``），``type_text`` 走字面量输入（``12+34=``）。

字符串里可以用 ``{{参数名}}`` 或 ``{{绑定名.字段}}`` 占位符；整个字符串只有
一个占位符时按原类型替换（``"{{index}}"`` → int），否则按字符串插值。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .tools import PARAM_TYPES, ToolError, to_input_schema
from .uia import UiaClient, UiaError

__all__ = [
    "ACTIONS",
    "Adapter",
    "AdapterError",
    "AdapterRunner",
    "AdapterTarget",
    "foreground_window",
    "load_adapter",
    "load_adapters",
    "parse_adapter",
    "adapter_tool_definitions",
    "validate_adapter",
    "validate_adapter_file",
]

ACTIONS = (
    "click",
    "set_text",
    "read_value",
    "press_key",
    "type_text",
    "wait",
    "inspect_window",
    "list_windows",
)

_LOCATE_FIELDS = (
    "name",
    "automation_id",
    "control_type",
    "class_name",
    "index",
    "path",
)

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}")


class AdapterError(Exception):
    """Raised when an adapter file is malformed or a step cannot be executed."""

    def __init__(self, message: str, *, code: str = "ADAPTER_INVALID") -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AdapterTarget:
    """How to identify the software's top-level window."""

    window_title_contains: str | None = None
    window_class: str | None = None
    pid: int | None = None

    def is_empty(self) -> bool:
        return not any(
            [self.window_title_contains, self.window_class, self.pid is not None]
        )

    def describe(self) -> str:
        parts = []
        if self.window_title_contains:
            parts.append(f"标题含 {self.window_title_contains!r}")
        if self.window_class:
            parts.append(f"类名 {self.window_class!r}")
        if self.pid is not None:
            parts.append(f"pid={self.pid}")
        return " / ".join(parts) if parts else "<未指定>"


@dataclass
class Adapter:
    """A validated adapter: identity, window target and its semantic tools."""

    name: str
    version: str
    target: AdapterTarget
    tools: list[dict] = field(default_factory=list)
    description: str = ""
    source: str | None = None

    def tool(self, name: str) -> dict:
        for definition in self.tools:
            if definition["name"] == name:
                return definition
        raise AdapterError(
            f"adapter {self.name!r} 没有工具 {name!r}", code="UNKNOWN_TOOL"
        )

    def tool_names(self) -> list[str]:
        return [definition["name"] for definition in self.tools]


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _load_document(path: Path) -> Any:
    suffix = path.suffix.lower()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdapterError(f"无法读取 adapter 文件 {path}: {exc}") from exc

    if suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise AdapterError(
                "读取 YAML adapter 需要 pyyaml，请执行 pip install pyyaml",
                code="BACKEND_MISSING",
            ) from exc
        try:
            return yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - yaml error type varies
            raise AdapterError(f"YAML 解析失败 {path}: {exc}") from exc

    if suffix == ".json":
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise AdapterError(f"JSON 解析失败 {path}: {exc}") from exc

    raise AdapterError(
        f"不支持的 adapter 格式 {suffix!r}，请用 .yaml / .yml / .json",
        code="ADAPTER_UNSUPPORTED_FORMAT",
    )


def _require_mapping(value: Any, label: str) -> dict:
    if not isinstance(value, dict):
        raise AdapterError(f"{label} 必须是对象，收到 {type(value).__name__}")
    return value


def _optional_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AdapterError(f"{label} 必须是字符串，收到 {type(value).__name__}")
    value = value.strip()
    return value or None


def _optional_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdapterError(f"{label} 必须是整数，收到 {type(value).__name__}")
    return value


def parse_adapter(data: Any, *, source: str | None = None) -> Adapter:
    """Build an :class:`Adapter` from already-parsed YAML/JSON data."""
    root = _require_mapping(data, "adapter 文件顶层")
    if "adapter" in root:
        meta = _require_mapping(root.get("adapter"), "adapter 段")
    else:
        # 简写：单 adapter 文件可以把 name/version/target 直接放顶层。
        meta = root

    name = _optional_str(meta.get("name"), "adapter.name")
    if not name:
        raise AdapterError("adapter.name 必填")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise AdapterError(
            f"adapter.name 必须是 snake_case（小写字母/数字/下划线），收到 {name!r}"
        )
    version = str(meta.get("version") or "1.0")

    target_raw = _require_mapping(meta.get("target"), "adapter.target")
    target = AdapterTarget(
        window_title_contains=_optional_str(
            target_raw.get("window_title_contains") or target_raw.get("window_title"),
            "target.window_title_contains",
        ),
        window_class=_optional_str(
            target_raw.get("window_class"), "target.window_class"
        ),
        pid=_optional_int(target_raw.get("pid"), "target.pid"),
    )
    if target.is_empty():
        raise AdapterError(
            "adapter.target 至少要给出 window_title_contains / window_class / pid 之一"
        )

    tools_raw = root.get("tools")
    if not isinstance(tools_raw, list) or not tools_raw:
        raise AdapterError("tools 必须是非空数组")

    tools = [_parse_tool(item, index) for index, item in enumerate(tools_raw)]
    seen: set[str] = set()
    for definition in tools:
        if definition["name"] in seen:
            raise AdapterError(f"tool 名称重复: {definition['name']}")
        seen.add(definition["name"])

    return Adapter(
        name=name,
        version=version,
        target=target,
        tools=tools,
        description=_optional_str(meta.get("description"), "adapter.description") or "",
        source=source,
    )


def _parse_tool(raw: Any, index: int) -> dict:
    label = f"tools[{index}]"
    item = _require_mapping(raw, label)
    name = _optional_str(item.get("name"), f"{label}.name")
    if not name:
        raise AdapterError(f"{label}.name 必填")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise AdapterError(f"{label}.name 必须是 snake_case，收到 {name!r}")

    description = _optional_str(item.get("description"), f"{label}.description")
    if not description:
        raise AdapterError(f"{label}.description 必填（要给 LLM 看）")

    params_raw = item.get("params") or []
    if not isinstance(params_raw, list):
        raise AdapterError(f"{label}.params 必须是数组")
    params = [_parse_param(param, f"{label}.params[{i}]") for i, param in enumerate(params_raw)]
    declared = {param["name"] for param in params}
    if len(declared) != len(params):
        raise AdapterError(f"{label}.params 有重名参数")

    returns_raw = item.get("returns")
    if returns_raw is None:
        returns = {"type": "json", "description": "步骤执行结果"}
    else:
        returns_map = _require_mapping(returns_raw, f"{label}.returns")
        returns_type = returns_map.get("type", "json")
        if returns_type not in ("str", "json"):
            raise AdapterError(f"{label}.returns.type 只能是 str 或 json")
        returns = {
            "type": returns_type,
            "description": str(returns_map.get("description") or "步骤执行结果"),
        }

    steps_raw = item.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise AdapterError(f"{label}.steps 必须是非空数组")
    steps = [_parse_step(step, f"{label}.steps[{i}]") for i, step in enumerate(steps_raw)]

    # 占位符只能引用已声明的参数或前序 step 的绑定名。
    bound: set[str] = set()
    for step_index, step in enumerate(steps):
        for placeholder in _iter_placeholders(step):
            root_name = placeholder.split(".")[0]
            if root_name in declared or root_name in bound or root_name == "window":
                continue
            raise AdapterError(
                f"{label}.steps[{step_index}] 引用了未定义的占位符 "
                f"{{{{ {placeholder} }}}}（可用参数: {sorted(declared) or '无'}；"
                f"前序绑定: {sorted(bound) or '无'}）"
            )
        if step.get("as"):
            bound.add(str(step["as"]))

    definition: dict[str, Any] = {
        "name": name,
        "description": description,
        "params": params,
        "returns": returns,
    }
    if item.get("examples"):
        definition["examples"] = [dict(example) for example in item["examples"]]
    return {**definition, "steps": steps}


def _parse_param(raw: Any, label: str) -> dict:
    item = _require_mapping(raw, label)
    name = _optional_str(item.get("name"), f"{label}.name")
    if not name:
        raise AdapterError(f"{label}.name 必填")
    param_type = item.get("type", "str")
    if param_type not in PARAM_TYPES:
        raise AdapterError(
            f"{label}.type 必须是 {'/'.join(PARAM_TYPES)}，收到 {param_type!r}"
        )
    default = item.get("default")
    if default is not None and not _type_matches(default, param_type):
        raise AdapterError(
            f"{label}.default 与 type={param_type} 不符: {default!r}"
        )
    return {
        "name": name,
        "type": param_type,
        "description": str(item.get("description") or ""),
        "required": bool(item.get("required", False)),
        "default": default,
    }


def _type_matches(value: Any, param_type: str) -> bool:
    if param_type == "str":
        return isinstance(value, str)
    if param_type == "bool":
        return isinstance(value, bool)
    if param_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if param_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def _parse_locate_path(raw: Any, label: str) -> list[dict]:
    """校验父链 path：``[{control_type, index}, ...]``，每层 type + 同类型序号。"""
    if not isinstance(raw, list) or not raw:
        raise AdapterError(f"{label} 必须是非空数组，形如 [{{control_type: Pane, index: 0}}]")
    levels: list[dict] = []
    for position, item in enumerate(raw):
        level = _require_mapping(item, f"{label}[{position}]")
        unknown = sorted(set(level) - {"control_type", "index"})
        if unknown:
            raise AdapterError(
                f"{label}[{position}] 含未知字段 {', '.join(unknown)}，可用: control_type, index"
            )
        control_type = _optional_str(level.get("control_type"), f"{label}[{position}].control_type")
        index = level.get("index", 0)
        if isinstance(index, bool) or not isinstance(index, int):
            raise AdapterError(f"{label}[{position}].index 必须是整数")
        if index < 0:
            raise AdapterError(f"{label}[{position}].index 不能为负")
        parsed: dict[str, Any] = {"control_type": control_type or "", "index": index}
        levels.append(parsed)
    return levels


def _parse_step(raw: Any, label: str) -> dict:
    item = _require_mapping(raw, label)
    action = _optional_str(item.get("action"), f"{label}.action")
    if not action:
        raise AdapterError(f"{label}.action 必填")
    if action not in ACTIONS:
        raise AdapterError(
            f"{label}.action 不支持 {action!r}，可用: {', '.join(ACTIONS)}"
        )

    step: dict[str, Any] = {"action": action}

    if "locate" in item and item["locate"] is not None:
        locate = _require_mapping(item["locate"], f"{label}.locate")
        unknown = sorted(set(locate) - set(_LOCATE_FIELDS))
        if unknown:
            raise AdapterError(
                f"{label}.locate 含未知字段 {', '.join(unknown)}，"
                f"可用: {', '.join(_LOCATE_FIELDS)}"
            )
        if not locate:
            raise AdapterError(f"{label}.locate 不能为空对象")
        if "path" in locate:
            locate = dict(locate)
            locate["path"] = _parse_locate_path(locate["path"], f"{label}.locate.path")
        step["locate"] = dict(locate)

    for key in ("text", "value", "keys", "as", "expect", "depth", "max_rows"):
        if key in item and item[key] is not None:
            step[key] = item[key]

    if "point" in item and item["point"] is not None:
        point = _require_mapping(item["point"], f"{label}.point")
        unknown = sorted(set(point) - {"x", "y"})
        if unknown:
            raise AdapterError(
                f"{label}.point 含未知字段 {', '.join(unknown)}，可用: x, y"
            )
        coords: dict[str, int] = {}
        for axis in ("x", "y"):
            if axis not in point:
                raise AdapterError(f"{label}.point 需要 x 与 y")
            value = point[axis]
            if isinstance(value, bool) or not isinstance(value, int):
                raise AdapterError(f"{label}.point.{axis} 必须是整数坐标")
            coords[axis] = value
        step["point"] = coords

    if "depth" in step:
        if isinstance(step["depth"], bool) or not isinstance(step["depth"], int):
            raise AdapterError(f"{label}.depth 必须是整数")
        if step["depth"] < 1 or step["depth"] > 12:
            raise AdapterError(f"{label}.depth 超出范围 1–12")

    if "ms" in item and item["ms"] is not None:
        value = item["ms"]
        # 允许占位符（如 "{{pause}}"），回放时再解析成整数毫秒。
        placeholder = isinstance(value, str) and _PLACEHOLDER.fullmatch(value.strip())
        if not placeholder:
            if isinstance(value, bool) or not isinstance(value, int):
                raise AdapterError(f"{label}.ms 必须是整数毫秒或占位符")
            if value < 0 or value > 600_000:
                raise AdapterError(f"{label}.ms 超出范围 0–600000")
        step["ms"] = value

    if "max_rows" in step:
        value = step["max_rows"]
        # 允许占位符（如 "{{limit}}"），回放时再解析成整数。
        placeholder = isinstance(value, str) and _PLACEHOLDER.fullmatch(value.strip())
        if not placeholder:
            if isinstance(value, bool) or not isinstance(value, int):
                raise AdapterError(f"{label}.max_rows 必须是整数或占位符")
            if value < 0 or value > 5000:
                raise AdapterError(f"{label}.max_rows 超出范围 0–5000")
        if action != "read_value":
            raise AdapterError(f"{label}: max_rows 只支持 read_value")

    if action == "set_text" and "text" not in step:
        raise AdapterError(f"{label}: set_text 需要 text 字段")
    if action == "press_key" and "keys" not in step:
        raise AdapterError(f"{label}: press_key 需要 keys 字段")
    if action == "type_text" and "text" not in step:
        raise AdapterError(f"{label}: type_text 需要 text 字段")
    if action == "wait" and "ms" not in step:
        raise AdapterError(f"{label}: wait 需要 ms 字段")
    # click 必须有定位条件（locate 或坐标 point）；set_text / read_value 允许省略
    # locate（引擎会退到窗口里唯一的文本控件，或返回窗口文本快照）。
    if action == "click" and "locate" not in step and "point" not in step:
        raise AdapterError(f"{label}: click 需要 locate 或 point 字段")
    if "point" in step and action != "click":
        raise AdapterError(f"{label}: point 只支持 click（含坐标回放的点击）")
    return step


def _iter_placeholders(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield from _PLACEHOLDER.findall(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_placeholders(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_placeholders(item)


def load_adapter(path: str | Path) -> Adapter:
    """Load and validate one adapter file."""
    target = Path(path)
    data = _load_document(target)
    return parse_adapter(data, source=str(target))


def load_adapters(paths: Sequence[str | Path]) -> list[Adapter]:
    """Load several adapters, rejecting duplicate adapter names."""
    adapters: list[Adapter] = []
    seen: set[str] = set()
    for path in paths:
        adapter = load_adapter(path)
        if adapter.name in seen:
            raise AdapterError(f"adapter 名称重复: {adapter.name}")
        seen.add(adapter.name)
        adapters.append(adapter)
    return adapters


# --------------------------------------------------------------------------
# ToolDefinition projection
# --------------------------------------------------------------------------


def adapter_tool_definitions(adapter: Adapter) -> list[dict]:
    """Project an adapter's tools into shared ToolDefinition v0.1 shape."""
    definitions: list[dict] = []
    for tool in adapter.tools:
        definitions.append(
            {
                "name": tool["name"],
                "description": tool["description"],
                "params": [dict(param) for param in tool["params"]],
                "returns": dict(tool["returns"]),
                "examples": [dict(example) for example in tool.get("examples", [])],
            }
        )
    return definitions


def adapter_input_schema(tool: Mapping[str, Any]) -> dict[str, Any]:
    """JSON Schema for one adapter tool, reusing the shared generator."""
    return to_input_schema(
        {
            "name": tool["name"],
            "params": tool["params"],
        }
    )


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------


def _resolve_path(scope: Mapping[str, Any], dotted: str) -> Any:
    current: Any = scope
    for part in dotted.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            raise AdapterError(
                f"占位符 {{{{ {dotted} }}}} 无法解析：{part!r} 不存在",
                code="ADAPTER_PLACEHOLDER",
            )
    return current


def _substitute(value: Any, scope: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value.strip())
        if whole is not None:
            return _resolve_path(scope, whole.group(1))
        return _PLACEHOLDER.sub(
            lambda match: str(_resolve_path(scope, match.group(1))), value
        )
    if isinstance(value, dict):
        return {key: _substitute(item, scope) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, scope) for item in value]
    return value


class AdapterRunner:
    """Execute an adapter's semantic tools against a live :class:`UiaClient`."""

    def __init__(
        self,
        client: UiaClient,
        adapter: Adapter,
        *,
        sleep=time.sleep,
        window_override: Mapping[str, Any] | None = None,
    ) -> None:
        self.client = client
        self.adapter = adapter
        self.sleep = sleep
        #: 允许调用方在目标窗口不唯一时临时指定 pid / 标题子串。
        self.window_override = {
            key: value
            for key, value in (window_override or {}).items()
            if value is not None
        }

    def _effective_target(self) -> AdapterTarget:
        override = self.window_override
        if not override:
            return self.adapter.target
        return AdapterTarget(
            window_title_contains=override.get(
                "window_title_contains", self.adapter.target.window_title_contains
            ),
            window_class=override.get("window_class", self.adapter.target.window_class),
            pid=override.get("pid", self.adapter.target.pid),
        )

    # -- window resolution -------------------------------------------------

    def resolve_window(self) -> dict:
        """Find the adapter's target window and return title/pid for primitives."""
        windows = self.client.list_windows()
        target = self._effective_target()
        candidates: list[dict] = []
        for window in windows:
            if target.pid is not None and window.get("pid") != target.pid:
                continue
            if target.window_class and str(window.get("class_name") or "") != target.window_class:
                continue
            if target.window_title_contains:
                title = str(window.get("title") or "")
                if target.window_title_contains.lower() not in title.lower():
                    continue
            rect = window.get("rect") or {}
            if not rect.get("width") and not rect.get("height"):
                continue
            candidates.append(window)
        if not candidates:
            titles = ", ".join(repr(w.get("title")) for w in windows[:8])
            raise AdapterError(
                f"adapter {self.adapter.name!r} 的目标窗口未找到"
                f"（{target.describe()}）；当前窗口: {titles}",
                code="WINDOW_NOT_FOUND",
            )
        if len(candidates) > 1:
            narrowed = self._prefer_exact_title(candidates, target)
            if narrowed is not None:
                return narrowed
            if target.pid is None:
                foreground = _foreground_window()
                if foreground is not None:
                    for window in candidates:
                        if window.get("pid") == foreground.get("pid") and str(
                            window.get("title") or ""
                        ) == str(foreground.get("title") or ""):
                            return window
                titles = ", ".join(repr(w.get("title")) for w in candidates[:5])
                raise AdapterError(
                    f"adapter {self.adapter.name!r} 匹配到 {len(candidates)} 个窗口"
                    f"（{titles}），请在 target 里加 pid 或更精确的 window_title_contains",
                    code="WINDOW_AMBIGUOUS",
                )
        return candidates[0]

    @staticmethod
    def _prefer_exact_title(
        candidates: Sequence[dict], target: AdapterTarget
    ) -> dict | None:
        """Several windows share a pid (Win11 Notepad) — pick the exact title match.

        记事本一个进程可以挂多个 ``*.txt - Notepad`` 窗口；调用方用完整文件名作为
        ``window_title_contains`` 时，按「标题去掉 ``*`` 前缀与 `` - Notepad`` 后缀后
        完全相等」挑一个，避免误操作到别的标签页。
        """
        wanted = (target.window_title_contains or "").strip().lower()
        if not wanted:
            return None
        best: dict | None = None
        best_score = -1
        for window in candidates:
            title = str(window.get("title") or "").strip().lower()
            bare = title.lstrip("*").strip()
            base = bare.split(" - ")[0].strip()
            if title == wanted:
                score = 3
            elif bare == wanted:
                score = 2
            elif base == wanted:
                score = 1
            else:
                continue
            if score > best_score or (
                score == best_score
                and best is not None
                and not title.startswith("*")
                and str(best.get("title") or "").strip().startswith("*")
            ):
                best, best_score = window, score
        return best

    # -- execution ---------------------------------------------------------

    def run(self, tool_name: str, args: Mapping[str, Any] | None = None) -> dict:
        """Execute one semantic tool and return the unified envelope."""
        try:
            tool = self.adapter.tool(tool_name)
        except AdapterError as exc:
            return _fail(exc.code, str(exc))

        try:
            resolved_args = _normalise_args(tool, args or {})
        except ToolError as exc:
            return _fail(exc.code, str(exc))

        scope: dict[str, Any] = dict(resolved_args)
        records: list[dict] = []
        result_data: Any = None
        try:
            window = self.resolve_window()
        except AdapterError as exc:
            return _fail(exc.code, str(exc))

        scope["window"] = window
        try:
            for index, step in enumerate(tool["steps"]):
                step_data, window, reresolved = self._run_step_retrying_window(
                    step, scope, window
                )
                if reresolved:
                    # 这一步触发了重解析，窗口标题已经是新的了：先刷新 scope，
                    # 再求值 expect —— 否则「动作 + 重解析」完成后比对用的还是旧
                    # 标题，一条本该通过的断言会莫名其妙地失败。
                    scope["window"] = window
                if step.get("as"):
                    scope[str(step["as"])] = step_data
                self._check_expectation(step, step_data, index, scope)
                record = {"index": index, "action": step["action"], "ok": True}
                if reresolved:
                    record["window_reresolved"] = True
                if isinstance(step_data, Mapping):
                    if step_data.get("method"):
                        record["method"] = step_data["method"]
                    # 档位级联的实际命中项：自动化档、name 档、父链档还是坐标档
                    if step_data.get("located_by"):
                        record["located_by"] = step_data["located_by"]
                records.append(record)
                result_data = step_data
        except AdapterError as exc:
            return _fail(
                exc.code,
                f"第 {len(records) + 1} 步失败: {exc}",
            )
        except UiaError as exc:
            return _fail(exc.code, f"第 {len(records) + 1} 步失败: {exc}")
        except Exception as exc:  # noqa: BLE001 - last resort envelope
            return _fail("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")

        return {
            "ok": True,
            "data": {
                "adapter": self.adapter.name,
                "tool": tool["name"],
                "window": {
                    "title": window.get("title"),
                    "pid": window.get("pid"),
                    "class_name": window.get("class_name"),
                },
                "steps": records,
                "result": result_data,
            },
        }

    def _run_step_retrying_window(
        self, step: Mapping[str, Any], scope: Mapping[str, Any], window: dict
    ) -> tuple[Any, dict, bool]:
        """跑一步；窗口标题已被前面的动作改掉时，重新解析目标窗口再重试这一步。

        有些软件把自己的状态写进窗口标题：Everything 是 ``<查询词> - Everything``、
        记事本是 ``*未保存.txt - Notepad``、浏览器切页面也会变。``run`` 在开头解析
        一次窗口是为了省掉每步一次枚举，但这一步之后标题就可能不再是原来那个，
        后续步骤按旧标题 + 旧 pid 定位必然失配。

        所以采用懒重解析：正常路径仍旧零额外成本，只有真的撞到 ``WINDOW_NOT_FOUND``
        才按 adapter 的 target 重新解析一次并重试该步；重新解析也失败时，如果旧 pid
        恰好只剩一个窗口，就按 pid 收敛（标题变了但进程没变，这是最常见的情形）。
        重试仍失败才把原始错误抛出去——不掩盖真正的「窗口没了」。
        """
        try:
            return self._run_step(step, scope, window), window, False
        except (AdapterError, UiaError) as exc:
            if _error_code(exc) != "WINDOW_NOT_FOUND":
                raise
            resolved = self._reresolve_window(window)
            if resolved is None:
                raise
            return self._run_step(step, scope, resolved), resolved, True

    def _reresolve_window(self, stale: Mapping[str, Any]) -> dict | None:
        """按 target 重新解析；再不行就按旧 pid 收敛到该进程唯一的窗口。"""
        try:
            return self.resolve_window()
        except AdapterError:
            pass
        stale_pid = stale.get("pid")
        if stale_pid is None:
            return None
        try:
            windows = self.client.list_windows()
        except UiaError:
            return None
        same_pid = [item for item in windows if item.get("pid") == stale_pid]
        if len(same_pid) != 1:
            return None
        rect = same_pid[0].get("rect") or {}
        if not rect.get("width") and not rect.get("height"):
            return None
        return same_pid[0]

    def _run_step(self, step: Mapping[str, Any], scope: Mapping[str, Any], window: dict) -> Any:
        action = step["action"]
        title = str(window.get("title") or "")
        pid = window.get("pid")
        # step 里的 {{window.*}} 必须跟着「这一步实际用的窗口」走：触发重解析的那
        # 一步，scope 里的 window 还是旧的，直接查会拿回旧标题。
        if scope.get("window") is not window:
            scope = {**scope, "window": window}

        if action == "wait":
            waited_ms = int(_substitute(step["ms"], scope))
            self.sleep(waited_ms / 1000.0)
            return {"waited_ms": waited_ms}

        if action == "list_windows":
            return {"windows": self.client.list_windows()}

        locate = _substitute(step.get("locate") or {}, scope)
        path = locate.get("path") if isinstance(locate.get("path"), list) else None
        kwargs = {
            "name": locate.get("name"),
            "automation_id": locate.get("automation_id"),
            "control_type": locate.get("control_type"),
            "class_name": locate.get("class_name"),
            "index": int(locate.get("index", 0) or 0),
            "pid": pid,
        }
        if path:
            kwargs["path"] = path

        if action == "click":
            if step.get("point"):
                point = step["point"]
                return self.client.click_point(
                    title, int(point["x"]), int(point["y"]), pid=pid
                )
            return self.client.click_control(title, **kwargs)
        if action == "set_text":
            text = str(_substitute(step["text"], scope))
            return self.client.set_text(title, text, mode="auto", **kwargs)
        if action == "read_value":
            if step.get("max_rows") is not None:
                return self.client.read_value(
                    title,
                    max_rows=int(_substitute(step["max_rows"], scope)),
                    **kwargs,
                )
            return self.client.read_value(title, **kwargs)
        if action == "press_key":
            keys = str(_substitute(step["keys"], scope))
            return self.client.press_key(title, keys, **kwargs)
        if action == "type_text":
            text = str(_substitute(step["text"], scope))
            return self.client.type_text(title, text, **kwargs)
        if action == "inspect_window":
            return self.client.inspect_window(
                title, pid=pid, max_depth=step.get("depth")
            )
        raise AdapterError(f"未实现的动作 {action!r}", code="ADAPTER_UNSUPPORTED_ACTION")

    @staticmethod
    def _check_expectation(
        step: Mapping[str, Any],
        step_data: Any,
        index: int,
        scope: Mapping[str, Any] | None = None,
    ) -> None:
        expect = step.get("expect")
        if not expect:
            return
        if not isinstance(step_data, Mapping):
            raise AdapterError(
                f"expect 只能用于返回对象的步骤（第 {index + 1} 步）",
                code="ADAPTER_EXPECT",
            )
        for key, wanted_raw in expect.items():
            wanted = (
                _substitute(wanted_raw, scope or {})
                if isinstance(wanted_raw, str)
                else wanted_raw
            )
            if key not in step_data:
                raise AdapterError(
                    f"expect.{key} 不存在于第 {index + 1} 步结果", code="ADAPTER_EXPECT"
                )
            actual = step_data[key]
            if isinstance(wanted, str) and key == "value":
                if wanted not in str(actual):
                    raise AdapterError(
                        f"第 {index + 1} 步校验失败：期望 value 含 {wanted!r}，实际 {actual!r}",
                        code="ADAPTER_EXPECT",
                    )
                continue
            if actual != wanted:
                raise AdapterError(
                    f"第 {index + 1} 步校验失败：{key} 期望 {wanted!r}，实际 {actual!r}",
                    code="ADAPTER_EXPECT",
                )


def _foreground_window() -> dict | None:
    """Return ``{"pid", "title"}`` for the current foreground window, if any.

    Several Notepad windows (or both a calculator and its toast) can match the
    same target pattern; preferring the window the user is looking at keeps
    ``run`` predictable without forcing a pid into every adapter.
    """
    return foreground_window()


def foreground_window() -> dict | None:
    """当前前台窗口的 ``{"pid", "title"}``；探测失败返回 ``None``（公开给 CLI 用）。"""
    try:
        import win32gui
        import win32process
    except ImportError:  # pragma: no cover - pywin32 ships with pywinauto
        return None
    try:
        handle = win32gui.GetForegroundWindow()
        if not handle:
            return None
        pid = win32process.GetWindowThreadProcessId(handle)[1]
        title = win32gui.GetWindowText(handle)
    except Exception:  # noqa: BLE001 - foreground probing is advisory
        return None
    return {"pid": pid, "title": title}


def _fail(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _error_code(exc: BaseException) -> str:
    """取错误信封里会用的 code：AdapterError / UiaError 都带 ``code`` 属性。"""
    return str(getattr(exc, "code", "") or "")


def _normalise_args(tool: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
    """Validate arguments against the adapter tool's declared params."""
    declared = {param["name"]: param for param in tool["params"]}
    unknown = sorted(set(args) - set(declared))
    if unknown:
        raise ToolError(f"未知参数: {', '.join(unknown)}")
    resolved: dict[str, Any] = {}
    for name, param in declared.items():
        value = args.get(name)
        if value is None:
            if param.get("required"):
                raise ToolError(f"缺少必填参数: {name}")
            if param.get("default") is not None:
                resolved[name] = param["default"]
            continue
        if not _type_matches(value, param["type"]):
            raise ToolError(
                f"参数 {name} 需要 {param['type']} 类型，收到 {type(value).__name__}"
            )
        resolved[name] = value
    return resolved


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def validate_adapter(
    adapters: Sequence[Adapter],
) -> dict[str, Any]:
    """Structural validation report for already-loaded adapters."""
    report: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()

    for adapter in adapters:
        if adapter.name in seen:
            errors.append(f"adapter 名称重复: {adapter.name}")
        seen.add(adapter.name)

        tool_reports = []
        for tool in adapter.tools:
            issues: list[str] = []
            if not tool.get("steps"):
                issues.append("steps 为空")
            for index, step in enumerate(tool.get("steps", [])):
                if step["action"] == "click" and "locate" not in step and "point" not in step:
                    issues.append(f"steps[{index}] click 缺 locate")
            if issues:
                errors.extend(f"{adapter.name}.{tool['name']}: {issue}" for issue in issues)
            schema = adapter_input_schema(tool)
            tool_reports.append(
                {
                    "name": tool["name"],
                    "params": [param["name"] for param in tool["params"]],
                    "required": schema.get("required", []),
                    "steps": len(tool.get("steps", [])),
                    "actions": [step["action"] for step in tool.get("steps", [])],
                }
            )

        report.append(
            {
                "adapter": adapter.name,
                "version": adapter.version,
                "source": adapter.source,
                "target": adapter.target.describe(),
                "tools": tool_reports,
            }
        )

    return {
        "ok": not errors,
        "data": {"adapters": report, "warnings": warnings},
        **({"error": {"code": "ADAPTER_INVALID", "message": "; ".join(errors)}} if errors else {}),
    }


def validate_adapter_file(path: str | Path) -> dict[str, Any]:
    """Validate one adapter file, turning load errors into an error envelope."""
    try:
        adapter = load_adapter(path)
    except AdapterError as exc:
        return _fail(exc.code, str(exc))
    return validate_adapter([adapter])
