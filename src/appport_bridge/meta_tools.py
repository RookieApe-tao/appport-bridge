"""Meta 工具：让模型只靠 MCP 就能走完「探索 → 录制 → 固化 → 验证 → 回放」。

原语工具（list_windows / inspect_window / click_control / set_text /
read_value）能驱动界面，但**产不出可复用的产物**：模型探索完就把结论留在
对话里，下次还得从头再来。这个模块补上缺失的那一段，全部走 MCP：

* :func:`read_session` —— 分页读取录制 session，模型自己看每一步记了什么；
* :func:`solidify_from_session` —— 把 session 固化成 adapter YAML **文本**，
  由模型自己决定落盘位置（MCP 服务器不替模型写文件）；
* :func:`validate_adapter` —— 直接校验一段 YAML 文本，复用 CLI validate 的
  同一套 ``parse_adapter`` + ``validate_adapter``，不另起一套规则；
* :func:`run_adapter_tool` —— 直接跑一段尚未落盘的 adapter YAML，让「改一版
  → 立刻回放验证」的迭代在同一个会话里闭合。

暴露策略见 :mod:`appport_bridge.mcp_server`：这些工具默认只随 ``--primitives``
（expert 档）出现，纯语义出口对终端用户仍然只有业务工具。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import Config
from .recorder import (
    NON_FLOW_ACTIONS,
    Session,
    SessionError,
    build_adapter_draft,
    dump_adapter_yaml,
    load_or_create_session,
    record_executed_step,
    resolve_window_meta,
)
from .solidify import (
    AdapterError,
    AdapterRunner,
    parse_adapter,
    validate_adapter as _validate_adapters,
)
from .tools import UiaClient, run_tool

__all__ = [
    "META_DEFINITIONS",
    "SessionRecorder",
    "call_meta_tool",
    "is_meta_tool",
]

#: 与 tools.py 的 ToolDefinition v0.1 同构，只是实现放在本模块。
META_DEFINITIONS: list[dict] = [
    {
        "name": "read_session",
        "description": (
            "分页读取录制 session（JSON）的内容：窗口信息、总步数、每一步的动作/"
             "参数/选择器/结果。录制完先用它确认步骤顺序和选择器质量，再决定怎么固化。"
        ),
        "params": [
            {
                "name": "session_path",
                "type": "str",
                "description": "session JSON 路径（绝对路径或相对当前目录）",
                "required": True,
                "default": None,
            },
            {
                "name": "offset",
                "type": "int",
                "description": "从第几步开始读（0 基），默认 0",
                "required": False,
                "default": 0,
            },
            {
                "name": "limit",
                "type": "int",
                "description": "最多返回几步，默认 20；配合 next_offset 翻页",
                "required": False,
                "default": 20,
            },
        ],
        "returns": {
            "type": "json",
            "description": "window/total_steps/offset/limit/steps/next_offset",
        },
    },
    {
        "name": "solidify_from_session",
        "description": (
            "把录制 session 固化成 adapter YAML 文本（不落盘，由调用方自己保存）。"
            "返回 yaml 文本、固化告警和校验结果；parametrize 可把第 N 步的值换成"
            "工具参数，形如 \"1=query,2=limit\"（N 从 1 开始）。"
        ),
        "params": [
            {
                "name": "session_path",
                "type": "str",
                "description": "session JSON 路径",
                "required": True,
                "default": None,
            },
            {
                "name": "tool",
                "type": "str",
                "description": "固化成哪个语义工具名（snake_case，如 list_files）",
                "required": True,
                "default": None,
            },
            {
                "name": "adapter_name",
                "type": "str",
                "description": "adapter 名称（snake_case），默认由工具名推导",
                "required": False,
                "default": None,
            },
            {
                "name": "description",
                "type": "str",
                "description": "工具描述（给 LLM 看），默认由录制信息生成",
                "required": False,
                "default": None,
            },
            {
                "name": "parametrize",
                "type": "str",
                "description": "把第 N 步的值参数化，形如 \"1=query,2=limit\"（N 从 1 开始）",
                "required": False,
                "default": None,
            },
            {
                "name": "window_class",
                "type": "str",
                "description": "覆盖 target.window_class（默认取录制时的窗口类名）",
                "required": False,
                "default": None,
            },
            {
                "name": "window_title_contains",
                "type": "str",
                "description": "覆盖 target.window_title_contains（默认取录制时的窗口标题）",
                "required": False,
                "default": None,
            },
            {
                "name": "redact_defaults",
                "type": "bool",
                "description": "清空参数默认值并抹掉未参数化的文本，分享 adapter 前建议打开",
                "required": False,
                "default": False,
            },
        ],
        "returns": {
            "type": "json",
            "description": "yaml（文本）/ warnings / validate（结构校验结果）",
        },
    },
    {
        "name": "validate_adapter",
        "description": (
            "校验一段 adapter YAML 文本（尚未落盘也可以），返回结构与 CLI "
            "validate 完全一致的结果：adapter/target/tools 概要，或错误码与原因。"
        ),
        "params": [
            {
                "name": "yaml_text",
                "type": "str",
                "description": "adapter YAML 全文",
                "required": True,
                "default": None,
            },
        ],
        "returns": {"type": "json", "description": "validate 报告（ok/data 或 ok/error）"},
    },
    {
        "name": "run_adapter_tool",
        "description": (
            "直接执行一段 adapter YAML 里的语义工具（不需要先落盘），用于"
            "「固化 → 改一版 → 立刻回放」的迭代。参数用 arguments_json 传，"
            "形如 {\"query\": \"report\"}。"
        ),
        "params": [
            {
                "name": "yaml_text",
                "type": "str",
                "description": "adapter YAML 全文",
                "required": True,
                "default": None,
            },
            {
                "name": "tool",
                "type": "str",
                "description": "要执行的语义工具名（adapter 里声明的 name）",
                "required": True,
                "default": None,
            },
            {
                "name": "arguments_json",
                "type": "str",
                "description": "工具参数，JSON 对象文本，如 {\"query\": \"a\"}；可省略",
                "required": False,
                "default": None,
            },
        ],
        "returns": {"type": "json", "description": "语义工具的执行信封（ok/data 或 ok/error）"},
    },
]

_META_NAMES = {definition["name"] for definition in META_DEFINITIONS}


def is_meta_tool(name: str) -> bool:
    return name in _META_NAMES


# --------------------------------------------------------------------------
# 参数小工具
# --------------------------------------------------------------------------


def _fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _as_text(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if value is None:
        return ""
    return str(value)


def _as_int(args: Mapping[str, Any], key: str, default: int) -> int:
    value = args.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{key} 需要整数")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 需要整数，收到 {value!r}") from exc


def _parse_parametrize(raw: str) -> dict[int, str]:
    """``"1=query,2=limit"`` → ``{0: "query", 1: "limit"}``（N 从 1 开始）。"""
    mapping: dict[int, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise ValueError(f"parametrize 需要 N=参数名 形式，收到 {pair!r}")
        left, _, name = pair.partition("=")
        try:
            index = int(left.strip())
        except ValueError as exc:
            raise ValueError(f"parametrize 的 N 必须是整数: {pair!r}") from exc
        if index < 1:
            raise ValueError(f"parametrize 的 N 从 1 开始: {pair!r}")
        cleaned = name.strip()
        if not cleaned:
            raise ValueError(f"parametrize 缺少参数名: {pair!r}")
        mapping[index - 1] = cleaned
    return mapping


def _parse_yaml_document(text: str) -> Any:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - 依赖已在 pyproject 声明
        raise AdapterError(
            "读取 YAML 需要 pyyaml，请执行 pip install pyyaml",
            code="BACKEND_MISSING",
        ) from exc
    try:
        return yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - yaml 异常类型随版本变化
        raise AdapterError(f"YAML 解析失败: {exc}") from exc


# --------------------------------------------------------------------------
# 实现
# --------------------------------------------------------------------------


def read_session(args: Mapping[str, Any]) -> dict[str, Any]:
    path = _as_text(args, "session_path").strip()
    if not path:
        return _fail("INVALID_ARGUMENT", "缺少 session_path")
    try:
        offset = max(0, _as_int(args, "offset", 0))
        limit = _as_int(args, "limit", 20)
    except ValueError as exc:
        return _fail("INVALID_ARGUMENT", str(exc))
    if limit <= 0:
        return _fail("INVALID_ARGUMENT", "limit 必须大于 0")

    try:
        session = Session.load(path)
    except SessionError as exc:
        return _fail(exc.code, str(exc))

    total = len(session.steps)
    chunk = [dict(step) for step in session.steps[offset : offset + limit]]
    next_offset = offset + len(chunk)
    return _ok(
        {
            "session": str(session.path),
            "window": session.window,
            "total_steps": total,
            "offset": offset,
            "limit": limit,
            "steps": chunk,
            "next_offset": next_offset if next_offset < total else None,
        }
    )


def solidify_from_session(args: Mapping[str, Any]) -> dict[str, Any]:
    path = _as_text(args, "session_path").strip()
    tool = _as_text(args, "tool").strip()
    if not path:
        return _fail("INVALID_ARGUMENT", "缺少 session_path")
    if not tool:
        return _fail("INVALID_ARGUMENT", "缺少 tool")

    try:
        parametrize = _parse_parametrize(_as_text(args, "parametrize"))
    except ValueError as exc:
        return _fail("INVALID_ARGUMENT", str(exc))

    try:
        session = Session.load(path)
    except SessionError as exc:
        return _fail(exc.code, str(exc))

    try:
        doc, warnings = build_adapter_draft(
            session,
            tool=tool.replace("-", "_"),
            adapter_name=_as_text(args, "adapter_name").strip() or None,
            description=_as_text(args, "description").strip() or None,
            parametrize=parametrize,
            window_class=_as_text(args, "window_class").strip() or None,
            window_title_contains=_as_text(args, "window_title_contains").strip() or None,
            redact_defaults=bool(args.get("redact_defaults")),
        )
    except SessionError as exc:
        return _fail(exc.code, str(exc))

    text = dump_adapter_yaml(doc)
    # 产物必须自证可用：同一段文本立刻过 parse + validate，别让模型拿着
    # 一份结构错误却"看着像样"的 YAML 去回放。
    try:
        adapter = parse_adapter(_parse_yaml_document(text), source="<generated>")
        report = _validate_adapters([adapter])
    except AdapterError as exc:
        return _fail(exc.code, f"生成的 YAML 未通过自校验: {exc}")

    data: dict[str, Any] = {
        "yaml": text,
        "warnings": warnings,
        "validate": report,
    }
    if not report.get("ok"):
        data["hint"] = "自校验未通过，先按 validate 的报错改 YAML 再回放"
    return _ok(data)


def validate_adapter(args: Mapping[str, Any]) -> dict[str, Any]:
    text = args.get("yaml_text")
    if not isinstance(text, str) or not text.strip():
        return _fail("INVALID_ARGUMENT", "缺少 yaml_text")
    try:
        adapter = parse_adapter(_parse_yaml_document(text), source="<inline>")
    except AdapterError as exc:
        return _fail(exc.code, str(exc))
    return _validate_adapters([adapter])


def run_adapter_tool(
    args: Mapping[str, Any],
    *,
    client: UiaClient | None = None,
    config: Any = None,
) -> dict[str, Any]:
    text = args.get("yaml_text")
    tool = _as_text(args, "tool").strip()
    if not isinstance(text, str) or not text.strip():
        return _fail("INVALID_ARGUMENT", "缺少 yaml_text")
    if not tool:
        return _fail("INVALID_ARGUMENT", "缺少 tool")

    raw_args = _as_text(args, "arguments_json").strip()
    call_args: dict[str, Any] = {}
    if raw_args:
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            return _fail("INVALID_ARGUMENT", f"arguments_json 不是合法 JSON: {exc}")
        if not isinstance(parsed, dict):
            return _fail("INVALID_ARGUMENT", "arguments_json 必须是 JSON 对象")
        call_args = parsed

    try:
        adapter = parse_adapter(_parse_yaml_document(text), source="<inline>")
    except AdapterError as exc:
        return _fail(exc.code, str(exc))

    if client is None:
        client = UiaClient(config or Config())
    runner = AdapterRunner(client, adapter)
    return runner.run(tool, call_args)


_IMPLEMENTATIONS: dict[str, Callable[..., dict[str, Any]]] = {
    "read_session": lambda args, client=None, config=None: read_session(args),
    "solidify_from_session": lambda args, client=None, config=None: solidify_from_session(args),
    "validate_adapter": lambda args, client=None, config=None: validate_adapter(args),
    "run_adapter_tool": lambda args, client=None, config=None: run_adapter_tool(
        args, client=client, config=config
    ),
}


def call_meta_tool(
    name: str,
    args: Mapping[str, Any],
    *,
    client: UiaClient | None = None,
    config: Any = None,
) -> dict[str, Any]:
    """执行一个 meta 工具，永远返回统一信封（不抛异常给 MCP 层）。"""
    try:
        return _IMPLEMENTATIONS[name](args, client=client, config=config)
    except KeyError:
        return _fail("UNKNOWN_TOOL", f"未知 meta 工具: {name}")
    except AdapterError as exc:
        return _fail(exc.code, str(exc))
    except SessionError as exc:
        return _fail(exc.code, str(exc))
    except OSError as exc:
        return _fail("IO_ERROR", str(exc))
    except Exception as exc:  # noqa: BLE001 - 最后兜底，别让 MCP 连接因为一个用例炸掉
        return _fail("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------
# MCP 场景的录制等价物：--record-file
# --------------------------------------------------------------------------


class SessionRecorder:
    """把每一次原语调用旁路追加进一个 session 文件。

    CLI 的 ``--record`` 只能包一条命令；MCP 会话是一连串工具调用，所以这里
    复用同一个 :class:`Session` 格式与 :func:`record_executed_step`——模型
    用原语探索完，调 ``solidify_from_session`` 就能直接固化，与 CLI 录制产物
    完全同构。

    接口里刻意把「动作本身成功」和「记账失败」分开：记账失败时仍返回动作
    结果，只在 ``recorded_error`` 里说明，否则一次 IO 抖动会连带把模型刚拿到
    的界面数据一起吞掉。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.client: UiaClient | None = None
        self.steps = 0

    def _client(self, config: Any) -> UiaClient:
        if self.client is None:
            self.client = UiaClient(config)
        return self.client

    def call(self, name: str, arguments: Mapping[str, Any], config: Any) -> dict[str, Any]:
        client = self._client(config)
        envelope = run_tool(name, arguments, client=client)
        if not envelope.get("ok"):
            return envelope
        if name in NON_FLOW_ACTIONS:
            # 探查动作（list_windows / inspect_window）不进 adapter，记下来只会
            # 让 session 变吵、还会把步骤序号推偏（parametrize 按序号指认）。
            return envelope

        window = str(arguments.get("window") or "")
        try:
            session = load_or_create_session(
                self.path,
                window=resolve_window_meta(client, window, arguments.get("pid")),
            )
            step = record_executed_step(
                client,
                session,
                name,
                dict(arguments),
                envelope.get("data"),
                max_depth=8,
            )
            session.save()
        except (SessionError, OSError, ValueError) as exc:
            data = envelope.get("data")
            if isinstance(data, dict):
                data["recorded_error"] = f"{type(exc).__name__}: {exc}"
            return envelope

        self.steps += 1
        data = envelope.get("data")
        if isinstance(data, dict):
            data["recorded"] = {
                "session": str(session.path),
                "step": step["index"],
                "action": step["action"],
            }
        return envelope
