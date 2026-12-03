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
from pathlib import Path
from typing import Any, List, Optional

import typer

from .config import Config, ConfigError, load_config
from .diagnostics import plm_diagnosis, related_window_pids
from .recorder import (
    Session,
    SessionError,
    build_adapter_draft,
    default_session_path,
    dump_adapter_yaml,
    load_or_create_session,
    record_executed_step,
    resolve_window_meta,
    run_interactive,
)
from .solidify import (
    AdapterError,
    AdapterRunner,
    foreground_window,
    load_adapters,
    validate_adapter,
)
from .tools import TOOL_DEFINITIONS, run_tool
from .uia import UiaClient, UiaError, WindowNotFoundError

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


def _resolve_session_path(raw: str | None, *, window: str | None = None) -> Path:
    """``--record notepad`` 这类不带目录的短名落到 ``%LOCALAPPDATA%\\AppPort\\sessions``。

    带目录的路径原样使用，方便用户显式放到仓库里做示例。默认目录不进 git，
    避免录制产物（含键入文本）被误提交。
    """
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.parent == Path(".") and candidate.name:
            return default_session_path(candidate.name)
        return candidate
    stem = "".join(ch for ch in (window or "session") if ch.isalnum() or ch in "-_") or "session"
    return default_session_path(stem)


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
    record_slot = "_opt_record"
    namespace[record_slot] = typer.Option(
        None,
        "--record",
        help="把本次调用追加进录制 session 文件（与 record 子命令同一格式）",
        show_default=False,
    )
    signature_parts.append(f"record: Optional[str] = {record_slot}")
    annotations["record"] = Optional[str]
    source = (
        f"def {tool_name}({', '.join(signature_parts)}):\n"
        f"    _dispatch({tool_name!r}, {{{body_args}}}, record)\n"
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


def _dispatch_command(
    name: str, args: dict[str, Any], record: Optional[str] = None
) -> None:
    arguments = {key: value for key, value in args.items() if value is not None}
    try:
        config = _load_config()
    except ConfigError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return
    if not record:
        _emit(run_tool(name, arguments, config=config))
        return

    # --record：原语照常执行，成功后把这一次调用旁路写进 session
    client = UiaClient(config)
    envelope = run_tool(name, arguments, client=client)
    if envelope.get("ok"):
        try:
            session = load_or_create_session(
                _resolve_session_path(record, window=str(arguments.get("window") or "")),
                window=resolve_window_meta(
                    client, str(arguments.get("window") or ""), arguments.get("pid")
                ),
            )
            step = record_executed_step(
                client, session, name, arguments, envelope.get("data"), max_depth=8
            )
            session.save()
            _STATE["recorded"] = {
                "session": str(session.path),
                "step": step["index"],
                "action": step["action"],
            }
            envelope.setdefault("data", {})
            if isinstance(envelope["data"], dict):
                envelope["data"]["recorded"] = _STATE["recorded"]
        except (SessionError, UiaError, OSError, ValueError) as exc:
            code = getattr(exc, "code", "RECORD_FAILED")
            envelope = {
                "ok": False,
                "error": {
                    "code": code,
                    "message": f"动作已成功但录制失败: {exc}",
                },
            }
    _emit(envelope)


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
        help="adapter 文件路径（.yaml/.yml/.json），可重复；"
        "adapter 用 --adapter/-a 传入，没有位置参数形式",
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
        None,
        "--pid",
        help="目标进程 pid；作为硬约束与 --window-title 一起筛选（覆盖 adapter.target.pid），两者都须匹配",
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


@app.command("record")
def _record(
    session_path: str = typer.Argument(
        "",
        help="session JSON 输出路径；只给短名（如 notepad.json）时写到 "
        "%LOCALAPPDATA%\\AppPort\\sessions\\，避免录制产物进仓库",
    ),
    window: str = typer.Option(
        ..., "--window", "-w", help="要录制的窗口标题（子串匹配，与 inspect-window 一致）"
    ),
    pid: Optional[int] = typer.Option(
        None,
        "--pid",
        help="目标进程 pid；与 --window 同时给出时两者都必须匹配，只给 --pid 时在该进程的窗口里选",
    ),
    max_depth: int = typer.Option(
        8, "--max-depth", help="快照选择器时遍历控件树的深度上限"
    ),
) -> None:
    """交互式录制：逐条输入 click/set-text/read-value/press-key/type-text 等命令。"""
    try:
        config = _load_config()
    except ConfigError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return

    client = UiaClient(config)
    try:
        session = Session.create(
            _resolve_session_path(session_path, window=window),
            window=resolve_window_meta(client, window, pid),
        )
    except (SessionError, UiaError) as exc:
        code = getattr(exc, "code", "SESSION_INVALID")
        _emit({"ok": False, "error": {"code": code, "message": str(exc)}})
        return

    try:
        envelope = run_interactive(
            client, session, window=window, pid=pid, max_depth=max_depth
        )
    except (SessionError, UiaError) as exc:
        code = getattr(exc, "code", "SESSION_INVALID")
        _emit({"ok": False, "error": {"code": code, "message": str(exc)}})
        return
    _emit(envelope)


@app.command("diagnose")
def _diagnose(
    window: Optional[str] = typer.Option(
        None,
        "--window",
        "-w",
        help="要诊断的窗口标题（子串匹配）；不给则诊断当前前台窗口",
    ),
    pid: Optional[int] = typer.Option(
        None,
        "--pid",
        help="目标进程 pid；与 --window 同时给出时两者都必须匹配，只给 --pid 时在该进程的窗口里选（多个则报错要求加 --window）",
    ),
    max_depth: int = typer.Option(
        6, "--max-depth", help="inspect 时展开的控件树深度（1-12）"
    ),
) -> None:
    """诊断目标窗口的 UIA 可访问性（控件树 + UWP/PLM 挂起检查），输出 JSON。

    UWP 应用（计算器、设置、画图）不活跃时会被系统挂起：进程还在、窗口还在，
    但内容树没挂载，UIA 只能看到外壳节点，此时点击必然 CONTROL_NOT_FOUND。
    这个子命令把"控件树有多大"和"是不是被挂起了"一次性报出来，用来区分
    「定位写错了」和「应用根本没跑起来」。
    """
    try:
        config = _load_config()
    except ConfigError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return

    client = UiaClient(config)
    all_windows: list[dict] = []
    try:
        if window:
            report = client.inspect_window(window, pid=pid, max_depth=max_depth)
            target = report["window"]
            resolved_pid = pid
            # 顺带留一份窗口清单：UWP 的宿主窗口与内容窗口标题相同、pid 不同，
            # 判断"是不是被挂起"时两个 pid 都得参与匹配（见 related_window_pids）。
            all_windows = client.list_windows()
            if resolved_pid is None:
                # 诊断要判断"窗口自己的进程是否被挂起"，pid 得先补上。
                # 与 _find_window_once 保持一致：先找标题完全相等的，再退回子串。
                lowered = window.lower()
                candidates = [
                    item
                    for item in all_windows
                    if lowered in str(item.get("title") or "").lower()
                ]
                exact = [
                    item
                    for item in candidates
                    if str(item.get("title") or "") == window
                ]
                chosen = (exact or candidates or [None])[0]
                if chosen is not None:
                    resolved_pid = chosen.get("pid")
            meta = {"window": report["window"].get("name"), "pid": resolved_pid}
        else:
            windows = client.list_windows()
            all_windows = windows
            if not windows:
                _emit(
                    {
                        "ok": False,
                        "error": {
                            "code": "WINDOW_NOT_FOUND",
                            "message": "未枚举到任何顶层窗口",
                        },
                    }
                )
                return
            if pid is not None:
                # 只给 --pid：在该进程的窗口里选；多个窗口必须让调用方消歧，
                # 不能悄悄退到前台窗口——那会把诊断指向另一个进程。
                scoped = [item for item in windows if item.get("pid") == pid]
                if not scoped:
                    titles = ", ".join(
                        repr(item.get("title")) for item in windows[:8]
                    )
                    _emit(
                        {
                            "ok": False,
                            "error": {
                                "code": "WINDOW_NOT_FOUND",
                                "message": f"未找到 pid={pid} 的窗口；当前可用窗口: {titles}",
                            },
                        }
                    )
                    return
                if len(scoped) > 1:
                    titles = ", ".join(
                        repr(item.get("title")) for item in scoped[:8]
                    )
                    _emit(
                        {
                            "ok": False,
                            "error": {
                                "code": "WINDOW_AMBIGUOUS",
                                "message": (
                                    f"pid={pid} 匹配到 {len(scoped)} 个窗口"
                                    f"（{titles}），请同时用 --window 指定标题"
                                ),
                            },
                        }
                    )
                    return
                target = scoped[0]
            else:
                fore = foreground_window()
                target = None
                if fore:
                    for item in windows:
                        if item["pid"] == fore["pid"] and item["title"] == fore["title"]:
                            target = item
                            break
                if target is None:
                    _emit(
                        {
                            "ok": False,
                            "error": {
                                "code": "WINDOW_NOT_FOUND",
                                "message": "没指定 --window 或 --pid，且前台窗口不在可枚举的顶层窗口里；请用 --window 指定",
                            },
                        }
                    )
                    return
            report = client.inspect_window(
                target["title"], pid=target["pid"], max_depth=max_depth
            )
            meta = {"window": target["title"], "pid": target["pid"]}
    except (UiaError, WindowNotFoundError) as exc:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": getattr(exc, "code", "UIA_ERROR"),
                    "message": str(exc),
                },
            }
        )
        return

    tree = report["window"]
    diagnosis = plm_diagnosis(
        {"pid": meta["pid"], "title": meta["window"] or ""},
        tree,
        related_pids=related_window_pids(
            all_windows, title=meta["window"] or "", pid=meta["pid"]
        ),
    )
    _emit(
        {
            "ok": True,
            "data": {
                "window": meta["window"],
                "pid": meta["pid"],
                "backend": report.get("backend"),
                "max_depth": report.get("max_depth"),
                "node_count": diagnosis.get("node_count"),
                "plm_suspected": diagnosis.get("plm_suspected"),
                "suspended": diagnosis.get("suspended", []),
                "hint": diagnosis.get("hint"),
            },
        }
    )


@app.command("solidify")
def _solidify(
    source: str = typer.Option(
        ..., "--from", help="录制好的 session JSON 路径"
    ),
    out: str = typer.Option(..., "--out", "-o", help="生成的 adapter YAML 路径"),
    tool: str = typer.Option(..., "--tool", help="固化成哪个语义工具名（snake_case）"),
    parametrize: List[str] = typer.Option(
        [],
        "--parametrize",
        help="把第 N 步的值换成占位符，形式 N=参数名（N 从 1 开始），可重复",
    ),
    adapter_name: Optional[str] = typer.Option(
        None, "--name", help="adapter 名称，默认由工具名推导"
    ),
    description: Optional[str] = typer.Option(
        None, "--description", help="工具描述（给 LLM 看）"
    ),
    window_class: Optional[str] = typer.Option(
        None, "--window-class", help="覆盖 target.window_class（默认取录制时的窗口类名）"
    ),
    window_title_contains: Optional[str] = typer.Option(
        None,
        "--window-title-contains",
        help="覆盖 target.window_title_contains（默认取录制时的窗口标题）",
    ),
    redact_defaults: bool = typer.Option(
        False,
        "--redact-defaults",
        help="把参数默认值置空，并抹掉未参数化的文本值（分享 adapter 前建议打开）",
    ),
) -> None:
    """把 session 固化成 adapter YAML 草稿（产物可直接 validate / run）。"""
    try:
        mapping = _parse_parametrize(parametrize)
    except ValueError as exc:
        _emit({"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}})
        return

    try:
        session = Session.load(source)
        doc, warnings = build_adapter_draft(
            session,
            tool=tool.replace("-", "_"),
            adapter_name=adapter_name,
            description=description,
            parametrize=mapping,
            window_class=window_class,
            window_title_contains=window_title_contains,
            redact_defaults=redact_defaults,
        )
    except SessionError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return

    text = dump_adapter_yaml(doc)
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")

    # 产物必须直接过 validate：先写盘再校验，避免"看着对其实不行"
    try:
        adapters = load_adapters([str(target)])
        report = validate_adapter(adapters)
    except AdapterError as exc:
        _emit({"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        return
    if not report.get("ok"):
        _emit(report)
        return
    _emit(
        {
            "ok": True,
            "data": {
                "adapter": str(target),
                "tool": doc["tools"][0]["name"],
                "steps": len(doc["tools"][0]["steps"]),
                "warnings": warnings,
                "validate": report["data"]["adapters"][0]["tools"][0],
            },
        }
    )


def _parse_parametrize(pairs: List[str]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"--parametrize 需要 N=参数名 形式，收到 {pair!r}")
        left, _, name = pair.partition("=")
        try:
            index = int(left.strip())
        except ValueError as exc:
            raise ValueError(f"--parametrize 的 N 必须是整数: {pair!r}") from exc
        if index < 1:
            raise ValueError(f"--parametrize 的 N 从 1 开始: {pair!r}")
        cleaned = name.strip()
        if not cleaned:
            raise ValueError(f"--parametrize 缺少参数名: {pair!r}")
        mapping[index - 1] = cleaned
    return mapping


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
