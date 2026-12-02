"""CLI 出口：每个 ToolDefinition 一个 typer 子命令。

子命令名由工具名 kebab-case 转换而来（``list_windows`` → ``list-windows``），
参数名 / 类型 / 必填性 / 默认值全部从 ToolDefinition 映射，输出统一 JSON 包装::

    appport-bridge list-windows
    appport-bridge inspect-window --window 记事本 --max-depth 2
    appport-bridge click-control --window 记事本 --name 保存
    appport-bridge set-text --window 记事本 --text "hello" --mode value
    appport-bridge read-value --window 记事本

声明式 adapter（语义工具）用两个独立子命令驱动::

    appport-bridge validate --adapter adapters\\notepad.yaml
    appport-bridge run write-note --adapter adapters\\notepad.yaml --text "你好"
    appport-bridge run calculate --adapter adapters\\calculator.yaml --arg a=12 --arg b=34

``--config`` 是全局选项，用于指定另外一份 config.toml（默认项目根目录）。
子命令的退出码：``0`` 表示成功（``ok: true``），``1`` 表示工具级失败。
"""

from __future__ import annotations

import json
from importlib import metadata
from typing import Any, List, Optional

import typer

from .config import Config, ConfigError, load_config
from .solidify import (
    AdapterError,
    AdapterRunner,
    load_adapters,
    validate_adapter,
)
from .tools import TOOL_DEFINITIONS, run_tool
from .uia import UiaClient

__all__ = ["app", "build_typer_app", "main", "package_version"]


def package_version() -> str:
    """Read the installed distribution version, falling back to the source tree."""
    try:
        return metadata.version("appport-bridge")
    except metadata.PackageNotFoundError:  # pragma: no cover - 源码树直接运行
        from . import __version__

        return __version__


_PY_TYPES: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
}

#: 当前进程的 --config 状态（typer 回调只在子命令前执行一次）。
_STATE: dict[str, Any] = {"path": None, "config": None}

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="AppPort Bridge —— 用 CLI 驱动没有 API 的 Windows 桌面软件（输出统一 JSON）",
)


def _to_kebab(name: str) -> str:
    return name.replace("_", "-")


def _load_config() -> Config:
    if _STATE["config"] is None:
        config, warnings = load_config(_STATE["path"])
        for warning in warnings:
            typer.echo(f"[appport-bridge] 配置警告: {warning}", err=True)
        _STATE["config"] = config
    return _STATE["config"]


def _emit(envelope: dict[str, Any]) -> None:
    typer.echo(json.dumps(envelope, ensure_ascii=False, default=str))
    raise typer.Exit(code=0 if envelope.get("ok") else 1)


def _make_command(definition: dict):
    """Create a typer-compatible function whose signature is the ToolDefinition.

    所有参数（含必填）都渲染成 ``--name`` 选项，与 README / 用户示例一致，
    例如 ``appport-bridge click-control --window 记事本 --name 保存``。
    """
    params = definition["params"]
    tool_name = definition["name"]

    namespace: dict[str, Any] = {}
    signature_parts: list[str] = []
    annotations: dict[str, Any] = {}
    for index, param in enumerate(params):
        py_type = _PY_TYPES[param["type"]]
        option = typer.Option(
            ... if param.get("required") else param.get("default"),
            f"--{param['name'].replace('_', '-')}",
            help=param["description"],
            show_default=not param.get("required") and param.get("default") is not None,
        )
        slot = f"_opt_{index}"
        namespace[slot] = option
        signature_parts.append(f"{param['name']}: {py_type.__name__} = {slot}")
        annotations[param["name"]] = py_type
    annotations["return"] = None

    body_args = ", ".join(f"{p['name']!r}: {p['name']}" for p in params)
    source = (
        f"def {tool_name}({', '.join(signature_parts)}):\n"
        f"    _dispatch({tool_name!r}, {{{body_args}}})\n"
    )
    namespace["_dispatch"] = _dispatch_command
    exec(compile(source, f"<cli:{tool_name}>", "exec"), namespace)  # noqa: S102
    command = namespace[tool_name]
    command.__annotations__ = annotations
    # 帮助文本：工具描述 + 每个参数的说明（typer 会把它们渲染成 --help）
    doc_lines = [definition["description"], ""]
    for param in params:
        suffix = "（必填）" if param.get("required") else "（可选）"
        doc_lines.append(f"{param['name']}: {param['description']}{suffix}")
    command.__doc__ = "\n".join(doc_lines)
    return command


def _dispatch_command(name: str, args: dict[str, Any]) -> None:
    arguments = {key: value for key, value in args.items() if value is not None}
    try:
        config = _load_config()
    except ConfigError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return
    _emit(run_tool(name, arguments, config=config))


def _version_callback(value: bool) -> None:
    if not value:
        return
    typer.echo(f"appport-bridge {package_version()}")
    raise typer.Exit(code=0)


@app.callback()
def _root(
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="config.toml 路径，默认项目根目录的 config.toml",
        show_default=False,
    ),
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="显示版本号并退出",
        show_default=False,
    ),
) -> None:
    """AppPort Bridge CLI。所有子命令输出统一 JSON 包装：成功 ok=true，失败 ok=false。"""
    _STATE["path"] = config
    _STATE["config"] = None


@app.command("validate")
def _validate(
    adapter: List[str] = typer.Option(
        ...,
        "--adapter",
        "-a",
        help="adapter 文件路径（.yaml/.yml/.json），可重复",
    ),
) -> None:
    """校验 adapter 文件结构并打印每个语义工具的参数与步骤摘要。"""
    try:
        adapters = load_adapters(adapter)
    except AdapterError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return
    _emit(validate_adapter(adapters))


@app.command("run")
def _run(
    tool: str = typer.Argument(..., help="要执行的语义工具名，例如 write-note"),
    adapter: List[str] = typer.Option(
        ...,
        "--adapter",
        "-a",
        help="adapter 文件路径，可重复（工具名跨文件唯一）",
    ),
    arg: List[str] = typer.Option(
        [],
        "--arg",
        "-p",
        help="工具参数，形式 name=value，整数/布尔会自动转换，可重复",
    ),
    pid: Optional[int] = typer.Option(
        None, "--pid", help="目标进程 pid，窗口不唯一时用它锁定（覆盖 adapter.target）"
    ),
    window_title: Optional[str] = typer.Option(
        None,
        "--window-title",
        help="目标窗口标题子串，窗口不唯一时用它缩小范围（覆盖 adapter.target）",
    ),
) -> None:
    """执行 adapter 里的一个语义工具，例如 run write-note -a notepad.yaml -p text=hi。"""
    try:
        config = _load_config()
    except ConfigError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return

    try:
        adapters = load_adapters(adapter)
    except AdapterError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return

    tool_name = tool.replace("-", "_")
    matches = [item for item in adapters if tool_name in item.tool_names()]
    if not matches:
        available = ", ".join(
            f"{item.name}/{name}" for item in adapters for name in item.tool_names()
        )
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "UNKNOWN_TOOL",
                    "message": f"adapter 里没有工具 {tool_name!r}；可用: {available}",
                },
            }
        )
        return
    if len(matches) > 1:
        names = ", ".join(item.name for item in matches)
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "ADAPTER_AMBIGUOUS",
                    "message": f"工具 {tool_name!r} 同时出现在 {names}，请只传一个 --adapter",
                },
            }
        )
        return

    try:
        arguments = _parse_args(arg)
    except ValueError as exc:
        _emit({"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}})
        return

    runner = AdapterRunner(
        UiaClient(config),
        matches[0],
        window_override={
            "pid": pid,
            "window_title_contains": window_title,
        },
    )
    _emit(runner.run(tool_name, arguments))


def _parse_args(pairs: List[str]) -> dict[str, Any]:
    """Turn ``["a=12", "operator=+"]`` into typed arguments."""
    parsed: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"--arg 需要 name=value 形式，收到 {pair!r}")
        name, _, raw = pair.partition("=")
        name = name.strip()
        if not name:
            raise ValueError(f"--arg 缺少参数名: {pair!r}")
        if name in parsed:
            raise ValueError(f"--arg 重复: {name}")
        parsed[name] = _coerce(raw)
    return parsed


def _coerce(raw: str) -> Any:
    text = raw.strip()
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered == "null":
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return raw


def build_typer_app() -> typer.Typer:
    """Register one subcommand per ToolDefinition (idempotent)."""
    if getattr(app, "_appport_registered", False):
        return app
    for definition in TOOL_DEFINITIONS:
        app.command(
            name=_to_kebab(definition["name"]),
            help=definition["description"],
        )(_make_command(definition))
    app._appport_registered = True  # type: ignore[attr-defined]
    return app


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``appport-bridge`` console script."""
    build_typer_app()
    try:
        app(args=argv)
    except typer.Exit as exc:
        return int(exc.exit_code or 0)
    except SystemExit as exc:  # click 在 standalone_mode 下用 SystemExit 退出
        return int(exc.code or 0)
    except ConfigError as exc:  # pragma: no cover - defensive
        typer.echo(f"[appport-bridge] {exc}", err=True)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
