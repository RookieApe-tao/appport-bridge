"""CLI 出口：每个 ToolDefinition 一个 typer 子命令。

子命令名由工具名 kebab-case 转换而来（``list_windows`` → ``list-windows``），
参数名 / 类型 / 必填性 / 默认值全部从 ToolDefinition 映射，输出统一 JSON 包装::

    appport-bridge list-windows
    appport-bridge inspect-window --window 记事本 --max-depth 2
    appport-bridge click-control --window 记事本 --name 保存
    appport-bridge set-text --window 记事本 --text "hello" --mode value
    appport-bridge read-value --window 记事本

``--config`` 是全局选项，用于指定另外一份 config.toml（默认项目根目录）。
子命令的退出码：``0`` 表示成功（``ok: true``），``1`` 表示工具级失败。
"""

from __future__ import annotations

import json
from typing import Any, Optional

import typer

from .config import Config, ConfigError, load_config
from .tools import TOOL_DEFINITIONS, run_tool

__all__ = ["app", "build_typer_app", "main"]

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


@app.callback()
def _root(
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="config.toml 路径，默认项目根目录的 config.toml",
        show_default=False,
    ),
) -> None:
    """AppPort Bridge CLI。所有子命令输出统一 JSON 包装：成功 ok=true，失败 ok=false。"""
    _STATE["path"] = config
    _STATE["config"] = None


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
