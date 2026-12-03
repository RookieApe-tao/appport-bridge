"""Tool definitions and their implementation.

Two things live here and they are deliberately separate:

* :data:`TOOL_DEFINITIONS` — plain-data declarations following the shared
  **ToolDefinition v0.1** contract (identical to the sibling ``appport-sdk``
  repository).  They are the single source of truth for both the MCP server and
  the CLI.
* :func:`run_tool` — the implementation dispatch that turns validated arguments
  into :class:`~appport_bridge.uia.UiaClient` calls.

Every tool returns the unified envelope::

    {"ok": true,  "data": ...}
    {"ok": false, "error": {"code": "...", "message": "..."}}
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from .config import Config
from .uia import UiaClient, UiaError

__all__ = [
    "TOOL_DEFINITIONS",
    "ToolError",
    "get_tool_definition",
    "get_tool_definitions",
    "to_input_schema",
    "run_tool",
    "ok",
    "fail",
]

PARAM_TYPES = ("str", "int", "float", "bool")


class ToolError(Exception):
    """Raised for caller mistakes; converted into an error envelope."""

    def __init__(self, message: str, *, code: str = "INVALID_ARGUMENT") -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# Declarations — ToolDefinition v0.1
# --------------------------------------------------------------------------

_WINDOW_PARAM = {
    "name": "window",
    "type": "str",
    "description": "窗口标题（完整标题或其中一段子串，大小写不敏感）",
    "required": True,
    "default": None,
}

_PID_PARAM = {
    "name": "pid",
    "type": "int",
    "description": "按进程 ID 选择窗口；与 window 同时给出时两者都必须匹配",
    "required": False,
    "default": None,
}

_LOCATE_PARAMS = [
    {
        "name": "name",
        "type": "str",
        "description": "控件的 UIA Name（可见文本）",
        "required": False,
        "default": None,
    },
    {
        "name": "automation_id",
        "type": "str",
        "description": "控件的 AutomationId，比 name 更稳定",
        "required": False,
        "default": None,
    },
    {
        "name": "control_type",
        "type": "str",
        "description": "控件类型过滤，如 Button / Edit / Document / MenuItem",
        "required": False,
        "default": None,
    },
    {
        "name": "index",
        "type": "int",
        "description": "匹配到多个控件时取第几个，从 0 开始",
        "required": False,
        "default": 0,
    },
]

TOOL_DEFINITIONS: list[dict] = [
    {
        "name": "list_windows",
        "description": (
            "枚举当前桌面上的顶层窗口，返回每个窗口的标题、进程 ID、窗口类名、"
            "控件类型和屏幕矩形。驱动某个软件前先用它确认窗口标题。"
        ),
        "params": [],
        "returns": {
            "type": "json",
            "description": "窗口数组，每项含 title/pid/class_name/control_type/rect/enabled",
        },
        "examples": [
            {
                "args": {},
                "result_hint": '{"ok": true, "data": {"windows": [{"title": "无标题 - Notepad", "pid": 1234, ...}]}}',
            }
        ],
    },
    {
        "name": "inspect_window",
        "description": (
            "按窗口标题或进程 ID 输出该窗口的 UI Automation 控件树，"
            "每个控件含 control_type/name/automation_id/rect/enabled。"
            "驱动陌生软件时先用它查看有哪些控件可以点。"
        ),
        "params": [
            _WINDOW_PARAM,
            _PID_PARAM,
            {
                "name": "max_depth",
                "type": "int",
                "description": "控件树最大深度，默认取配置 inspect.max_depth",
                "required": False,
                "default": None,
            },
            {
                "name": "include_disabled",
                "type": "bool",
                "description": "是否包含被禁用的控件，默认取配置 inspect.include_disabled",
                "required": False,
                "default": None,
            },
        ],
        "returns": {"type": "json", "description": "嵌套控件树 window/backend/max_depth"},
        "examples": [
            {
                "args": {"window": "记事本"},
                "result_hint": '{"ok": true, "data": {"window": {"control_type": "Window", "children": [...]}}}',
            }
        ],
    },
    {
        "name": "click_control",
        "description": (
            "按 name 或 automation_id 在窗口内定位控件并点击。优先使用 UIA "
            "点击；UIA 点击失败时自动降级为控件矩形中心坐标点击，"
            "坐标点击会套用拟人化鼠标轨迹（可在配置中关闭）。"
        ),
        "params": [
            _WINDOW_PARAM,
            *_LOCATE_PARAMS,
            _PID_PARAM,
            {
                "name": "coordinates",
                "type": "bool",
                "description": "true 时跳过 UIA 点击，直接用拟人化坐标点击",
                "required": False,
                "default": False,
            },
        ],
        "returns": {
            "type": "json",
            "description": "定位到的控件信息、实际使用的 method（uia/coordinates）与拟人化参数",
        },
        "examples": [
            {
                "args": {"window": "记事本", "name": "保存"},
                "result_hint": '{"ok": true, "data": {"control": {"name": "保存"}, "method": "uia"}}',
            }
        ],
    },
    {
        "name": "set_text",
        "description": (
            "向控件写入文本。默认先尝试 UIA ValuePattern/SetValue 快速通道，"
            "不支持时降级为聚焦后模拟逐字符键入（带拟人化随机间隔）。"
            "mode=value 强制快速通道，mode=type 强制模拟键入。"
        ),
        "params": [
            _WINDOW_PARAM,
            {
                "name": "text",
                "type": "str",
                "description": "要写入的文本",
                "required": True,
                "default": None,
            },
            *_LOCATE_PARAMS,
            _PID_PARAM,
            {
                "name": "mode",
                "type": "str",
                "description": "写入方式：auto（默认）/ value（仅 ValuePattern）/ type（仅模拟键入）",
                "required": False,
                "default": "auto",
            },
        ],
        "returns": {"type": "json", "description": "定位到的控件与实际使用的 method"},
        "examples": [
            {
                "args": {"window": "记事本", "text": "hello"},
                "result_hint": '{"ok": true, "data": {"method": "value_pattern"}}',
            }
        ],
    },
    {
        "name": "read_value",
        "description": (
            "读取控件的值（ValuePattern 优先，其次 Texts）；不指定控件或 snapshot=true "
            "时返回整窗文本快照。max_rows>0 时把列表/表格控件（List、Table、Tree）"
            "按行拆成二维数组返回，用于读取搜索结果、文件列表这类表格数据。"
            "写入后用它回读校验。"
        ),
        "params": [
            _WINDOW_PARAM,
            *_LOCATE_PARAMS,
            _PID_PARAM,
            {
                "name": "snapshot",
                "type": "bool",
                "description": "true 时直接返回窗口文本快照，忽略定位参数",
                "required": False,
                "default": False,
            },
            {
                "name": "max_rows",
                "type": "int",
                "description": (
                    "最多读取多少行；0（默认）不按行拆分。仅对列表/表格控件有效，"
                    "返回 rows（二维数组）与 row_count，value 同时给一份拼接文本"
                ),
                "required": False,
                "default": 0,
            },
        ],
        "returns": {
            "type": "json",
            "description": "value、source（control/rows/window_snapshot）；max_rows>0 时附 rows 与 row_count",
        },
        "examples": [
            {
                "args": {"window": "记事本"},
                "result_hint": '{"ok": true, "data": {"source": "window_snapshot", "value": "hello"}}',
            },
            {
                "args": {"window": "Everything", "automation_id": "10020", "max_rows": 5},
                "result_hint": '{"ok": true, "data": {"source": "rows", "row_count": 5, "rows": [["a.txt", "D:\\\\", "", "2026/12/2 14:22"]]}}',
            },
        ],
    },
    {
        "name": "press_key",
        "description": (
            "向窗口或控件发送按键（enter、tab、ctrl+s、f5 这类）。语义与 adapter "
            "里 press_key 动作完全一致，用于「写完后确认」「切换焦点」「提交表单」"
            "这类没有可点控件的动作。按键永远发给前台窗口，所以会先把目标窗口拉到"
            "前台——和模拟键入一样会抢焦点。"
        ),
        "params": [
            _WINDOW_PARAM,
            {
                "name": "keys",
                "type": "str",
                "description": (
                    "按键组合，如 enter / tab / esc / ctrl+s / alt+f4 / f5；"
                    "单个字符直接发送，其余走 uiautomation 的 {ENTER} 这类写法"
                ),
                "required": True,
                "default": None,
            },
            *_LOCATE_PARAMS,
            _PID_PARAM,
            {
                "name": "repeat",
                "type": "int",
                "description": "重复发送次数，默认 1",
                "required": False,
                "default": 1,
            },
            {
                "name": "interval_ms",
                "type": "int",
                "description": (
                    "重复之间的间隔毫秒数；0（默认）沿用 [humanize] 的键入延迟"
                ),
                "required": False,
                "default": 0,
            },
        ],
        "returns": {
            "type": "json",
            "description": "normalized（规范化后的按键串）、repeat、located_by、method",
        },
        "examples": [
            {
                "args": {"window": "7-Zip", "keys": "enter"},
                "result_hint": '{"ok": true, "data": {"method": "keys", "normalized": "{ENTER}"}}',
            },
            {
                "args": {"window": "记事本", "keys": "enter", "repeat": 2},
                "result_hint": '{"ok": true, "data": {"repeat": 2}}',
            },
        ],
    },
]


def get_tool_definitions() -> list[dict]:
    """Return all tool definitions (a copy, so callers cannot mutate the source)."""
    return [
        {
            **definition,
            "params": [dict(param) for param in definition["params"]],
            "returns": dict(definition["returns"]),
            "examples": [dict(example) for example in definition.get("examples", [])],
        }
        for definition in TOOL_DEFINITIONS
    ]


def get_tool_definition(name: str) -> dict:
    for definition in TOOL_DEFINITIONS:
        if definition["name"] == name:
            return definition
    raise KeyError(name)


# --------------------------------------------------------------------------
# Schema generation
# --------------------------------------------------------------------------


_JSON_TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}


def to_input_schema(definition: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a ToolDefinition into a JSON Schema object for MCP ``inputSchema``."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in definition["params"]:
        if param["type"] not in PARAM_TYPES:
            raise ToolError(
                f"工具 {definition['name']} 的参数 {param['name']} 类型非法: {param['type']}",
                code="INVALID_DEFINITION",
            )
        prop: dict[str, Any] = {
            "type": _JSON_TYPES[param["type"]],
            "description": param["description"],
        }
        if param.get("default") is not None:
            prop["default"] = param["default"]
        properties[param["name"]] = prop
        if param.get("required"):
            required.append(param["name"])
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


# --------------------------------------------------------------------------
# Envelope + argument handling
# --------------------------------------------------------------------------


def ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


_COERCE = {
    "str": lambda value: value if isinstance(value, str) else None,
    "int": lambda value: (
        int(value)
        if isinstance(value, int) and not isinstance(value, bool)
        else (int(value) if isinstance(value, float) and value.is_integer() else None)
    ),
    "float": lambda value: (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    ),
    "bool": lambda value: value if isinstance(value, bool) else None,
}


def _normalise_args(definition: Mapping[str, Any], args: Mapping[str, Any]) -> dict:
    declared = {param["name"]: param for param in definition["params"]}
    unknown = sorted(set(args) - set(declared))
    if unknown:
        raise ToolError(f"未知参数: {', '.join(unknown)}")
    resolved: dict[str, Any] = {}
    for name, param in declared.items():
        if name in args and args[name] is not None:
            coerced = _COERCE[param["type"]](args[name])
            if coerced is None:
                raise ToolError(
                    f"参数 {name} 需要 {param['type']} 类型，收到 {type(args[name]).__name__}"
                )
            resolved[name] = coerced
        elif param.get("required"):
            raise ToolError(f"缺少必填参数: {name}")
        elif param.get("default") is not None:
            resolved[name] = param["default"]
    return resolved


# --------------------------------------------------------------------------
# Implementations
# --------------------------------------------------------------------------


def _impl_list_windows(client: UiaClient, args: dict) -> Any:
    return {"windows": client.list_windows()}


def _impl_inspect_window(client: UiaClient, args: dict) -> Any:
    return client.inspect_window(
        args["window"],
        pid=args.get("pid"),
        max_depth=args.get("max_depth"),
        include_disabled=args.get("include_disabled"),
    )


def _impl_click_control(client: UiaClient, args: dict) -> Any:
    return client.click_control(
        args["window"],
        name=args.get("name"),
        automation_id=args.get("automation_id"),
        control_type=args.get("control_type"),
        index=args.get("index", 0),
        pid=args.get("pid"),
        force_coordinates=bool(args.get("coordinates", False)),
    )


def _impl_set_text(client: UiaClient, args: dict) -> Any:
    return client.set_text(
        args["window"],
        args["text"],
        name=args.get("name"),
        automation_id=args.get("automation_id"),
        control_type=args.get("control_type"),
        index=args.get("index", 0),
        pid=args.get("pid"),
        mode=args.get("mode", "auto"),
    )


def _impl_read_value(client: UiaClient, args: dict) -> Any:
    return client.read_value(
        args["window"],
        name=args.get("name"),
        automation_id=args.get("automation_id"),
        control_type=args.get("control_type"),
        index=args.get("index", 0),
        pid=args.get("pid"),
        snapshot=bool(args.get("snapshot", False)),
        max_rows=int(args.get("max_rows", 0) or 0),
    )


def _impl_press_key(client: UiaClient, args: dict) -> Any:
    return client.press_key(
        args["window"],
        args["keys"],
        name=args.get("name"),
        automation_id=args.get("automation_id"),
        control_type=args.get("control_type"),
        index=args.get("index", 0),
        pid=args.get("pid"),
        repeat=int(args.get("repeat", 1) or 1),
        interval_ms=int(args.get("interval_ms", 0) or 0),
    )


_IMPLEMENTATIONS = {
    "list_windows": _impl_list_windows,
    "inspect_window": _impl_inspect_window,
    "click_control": _impl_click_control,
    "set_text": _impl_set_text,
    "read_value": _impl_read_value,
    "press_key": _impl_press_key,
}


def run_tool(
    name: str,
    args: Mapping[str, Any] | None = None,
    *,
    client: UiaClient | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Validate ``args`` against the definition and execute the tool.

    Returns the unified envelope; never raises for expected failures.
    """
    try:
        definition = get_tool_definition(name)
    except KeyError:
        return fail("UNKNOWN_TOOL", f"未知工具: {name}")

    try:
        resolved = _normalise_args(definition, args or {})
    except ToolError as exc:
        return fail(exc.code, str(exc))

    active = client
    if active is None:
        active = UiaClient(config or Config())

    try:
        return ok(_IMPLEMENTATIONS[name](active, resolved))
    except UiaError as exc:
        return fail(exc.code, str(exc))
    except ToolError as exc:
        return fail(exc.code, str(exc))
    except FileNotFoundError as exc:
        return fail("NOT_FOUND", str(exc))
    except Exception as exc:  # noqa: BLE001 - last resort envelope
        return fail("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")


def iter_tool_names() -> Iterable[str]:
    return (definition["name"] for definition in TOOL_DEFINITIONS)
