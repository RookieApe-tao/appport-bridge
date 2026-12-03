"""录制器：把一次真实的操作过程记成 session，再固化成 adapter 草稿。

设计取舍（capture 模式，不是全局钩子）：
    * 不监听系统鼠标/键盘——那需要管理员级 hook，且钩子拿到的是坐标与按键，
      回映射成「哪个 UIA 控件」几乎不可靠。
    * 改为「用户/AI 通过原语操作，每一步成功后立刻快照控件定位信息」。
      这样录音的粒度天然就是 UIA 选择器，导出即 adapter 的 steps。

产物：
    session JSON（``appport-session/1``） → ``solidify`` → adapter YAML 草稿。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .tools import fail
from .uia import UiaClient, UiaError

SESSION_SCHEMA = "appport-session/1"

#: 录制产物默认落盘目录：用户本地应用数据，不进项目目录、不进 git。
SESSION_DIR_ENV = "APPPORT_SESSION_DIR"


def default_session_dir() -> Path:
    """``%LOCALAPPDATA%\\AppPort\\sessions``（可用 ``APPPORT_SESSION_DIR`` 覆盖）。"""
    override = os.environ.get(SESSION_DIR_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "AppPort" / "sessions"
    return Path.home() / ".appport" / "sessions"


def default_session_path(name: str) -> Path:
    """把 ``notepad`` 之类的短名解析成默认目录里的 ``notepad.json``。"""
    candidate = Path(name)
    if candidate.suffix.lower() != ".json":
        candidate = candidate.with_suffix(".json")
    return default_session_dir() / candidate.name

#: 交互命令 → 执行时要调的动作名
COMMAND_ALIASES = {
    "click": "click",
    "click-control": "click",
    "set-text": "set_text",
    "set_text": "set_text",
    "read-value": "read_value",
    "read_value": "read_value",
    "press-key": "press_key",
    "press_key": "press_key",
    "type-text": "type_text",
    "type_text": "type_text",
    "wait": "wait",
    "inspect": "inspect_window",
    "inspect-window": "inspect_window",
    "list-windows": "list_windows",
}

#: 这些动作不会进 adapter（属于探查，不属于流程）
NON_FLOW_ACTIONS = ("inspect_window", "list_windows")


def normalise_action(action: str) -> str:
    """把工具名/交互命令名统一成 adapter 里的动作名。

    MCP 的 ``--record-file`` 与 CLI 的 ``--record`` 记的是**工具名**
    （``click_control``），而 adapter 的动作名是 ``click``——不归一化的话录下来
    的 session 会在固化时被判成「不支持的动作」。
    """
    key = str(action or "").strip().replace("_", "-").lower()
    return COMMAND_ALIASES.get(key, key.replace("-", "_"))

#: 这些动作要控件定位信息，固化时需要选择器（其它动作不关心）
_LOCATING_ACTIONS = ("click", "set_text", "read_value", "press_key", "type_text")

_LOCATE_KEYS = ("name", "automation_id", "control_type", "class_name", "index", "pid")

_HELP = """可用命令：
  click --name 保存                 点击控件（name / automation-id / control-type 任选）
  set-text --text 你好              写入文本（--control-type Document 可指定目标）
  read-value                        读回控件值或窗口文本快照
  press-key ctrl+s                  发送按键
  type-text 12+34=                  模拟键入字面量（+ 号不会被当修饰键）
  wait 500                          等待若干毫秒
  inspect --max-depth 3             打印控件树摘要（不进 adapter）
  list-windows                      列出窗口（不进 adapter）
  undo                              撤销最后一步记录
  save [路径]                       落盘（默认就是启动时给的路径）
  quit                              退出（自动落盘）
"""


class SessionError(Exception):
    """session 读写或校验失败。"""

    def __init__(self, message: str, *, code: str = "SESSION_INVALID") -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# session 数据结构
# --------------------------------------------------------------------------


@dataclass
class Session:
    """一份录制结果。"""

    path: Path
    window: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    schema: str = SESSION_SCHEMA
    created_at: str = ""
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "created_at": self.created_at,
            "window": dict(self.window),
            "steps": list(self.steps),
        }

    def append(self, step: Mapping[str, Any]) -> dict[str, Any]:
        record = dict(step)
        record["index"] = len(self.steps)
        self.steps.append(record)
        return record

    def undo(self) -> dict[str, Any] | None:
        if not self.steps:
            return None
        return self.steps.pop()

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict()
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.path = target
        return target

    @classmethod
    def create(
        cls,
        path: str | Path,
        *,
        window: Mapping[str, Any] | None = None,
        source: str | None = None,
    ) -> "Session":
        return cls(
            path=Path(path),
            window=dict(window or {}),
            created_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            source=source,
        )

    @classmethod
    def load(cls, path: str | Path) -> "Session":
        target = Path(path)
        if not target.exists():
            raise SessionError(f"session 文件不存在: {target}", code="SESSION_NOT_FOUND")
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SessionError(f"session 不是合法 JSON: {exc}", code="SESSION_INVALID") from exc
        if not isinstance(data, dict):
            raise SessionError("session 顶层必须是对象", code="SESSION_INVALID")
        schema = data.get("schema")
        if schema != SESSION_SCHEMA:
            raise SessionError(
                f"不支持的 session schema {schema!r}（期望 {SESSION_SCHEMA}）",
                code="SESSION_SCHEMA",
            )
        steps = data.get("steps") or []
        if not isinstance(steps, list):
            raise SessionError("session.steps 必须是数组", code="SESSION_INVALID")
        window = data.get("window") or {}
        if not isinstance(window, dict):
            raise SessionError("session.window 必须是对象", code="SESSION_INVALID")
        return cls(
            path=target,
            window=dict(window),
            steps=[dict(step) for step in steps if isinstance(step, dict)],
            schema=schema,
            created_at=str(data.get("created_at") or ""),
            source=str(target),
        )


def load_or_create_session(
    path: str | Path,
    *,
    window: Mapping[str, Any] | None = None,
) -> Session:
    """追加模式：文件存在就接着写，不存在就新建。"""
    target = Path(path)
    if target.exists():
        session = Session.load(target)
        if window:
            session.window = {**session.window, **{k: v for k, v in window.items() if v}}
        return session
    return Session.create(target, window=window)


# --------------------------------------------------------------------------
# 选择器快照
# --------------------------------------------------------------------------


def _describe(node: Mapping[str, Any]) -> str:
    control_type = node.get("control_type") or "Control"
    name = node.get("name") or ""
    automation_id = node.get("automation_id") or ""
    suffix = name or automation_id
    return f"{control_type}[{suffix}]" if suffix else str(control_type)


def _iter_tree(
    node: Mapping[str, Any],
    path: Sequence[str],
    levels: Sequence[dict[str, Any]] = (),
) -> Iterable[tuple[dict, list[str], list[dict[str, Any]]]]:
    """深度优先遍历。

    ``path`` 是从根到当前节点（含自身）的标签链，给人看；
    ``levels`` 是结构化的父链（``[{"control_type": ..., "index": N}]``），
    给 ``locate.path`` 级联档用——同一父节点下按 control_type 分组取序号。
    """
    here = [*path, _describe(node)]
    yield node, here, [*levels]
    counts: dict[str, int] = {}
    child_levels: list[dict[str, Any]] = []
    for child in node.get("children") or []:
        control_type = str(child.get("control_type") or "")
        key = control_type.lower()
        index = counts.get(key, 0)
        counts[key] = index + 1
        child_levels.append({"control_type": control_type, "index": index})
    for child, level in zip(node.get("children") or [], child_levels):
        yield from _iter_tree(child, here, [*levels, level])


def _same_control(node: Mapping[str, Any], control: Mapping[str, Any]) -> bool:
    """按 (automation_id / name, control_type) 判断是不是同一个控件。"""
    automation_id = control.get("automation_id") or ""
    name = control.get("name") or ""
    control_type = control.get("control_type") or ""
    if automation_id:
        if (node.get("automation_id") or "") != automation_id:
            return False
    elif name:
        if (node.get("name") or "") != name:
            return False
    else:
        return False
    if control_type and (node.get("control_type") or "") != control_type:
        return False
    return True


def snapshot_selector(
    client: UiaClient,
    window: Mapping[str, Any],
    *,
    control: Mapping[str, Any] | None = None,
    located_by: str | None = None,
    max_depth: int = 8,
) -> dict[str, Any]:
    """把一次操作命中的控件快照成可固化的选择器。

    ``automation_id`` / ``name`` / ``control_type`` 来自操作结果的 ``control`` 字段；
    ``index`` 与 ``path`` 通过重新遍历控件树补齐（拿不到就留空，不影响固化）。
    """
    selector: dict[str, Any] = {
        "automation_id": (control or {}).get("automation_id") or "",
        "name": (control or {}).get("name") or "",
        "control_type": (control or {}).get("control_type") or "",
        "class_name": (control or {}).get("class_name") or "",
        "index": 0,
        "path": [],
        "path_levels": [],
        "rect": dict((control or {}).get("rect") or {}),
        "located_by": located_by or "",
    }
    if control is None:
        return selector

    title = str(window.get("title") or "")
    pid = window.get("pid")
    try:
        tree = client.inspect_window(title, pid=pid, max_depth=max_depth)["window"]
    except (UiaError, KeyError, TypeError):
        return selector

    matches: list[tuple[dict, list[str], list[dict[str, Any]]]] = []
    for node, path, levels in _iter_tree(tree, []):
        if node is tree:
            continue
        if _same_control(node, control):
            matches.append((node, path, levels))

    if not matches:
        return selector

    # 同 identity 的控件可能不止一个（多个同名按钮）：用矩形挑出真正被操作的那个，
    # index 取它在同类匹配中的序号—与 locate(name=..., index=...) 的语义一致。
    wanted_rect = selector["rect"]
    chosen = 0
    if len(matches) > 1 and wanted_rect:
        for position, (node, _, _) in enumerate(matches):
            if dict(node.get("rect") or {}) == wanted_rect:
                chosen = position
                break
    node, path, levels = matches[chosen]
    selector["path"] = path
    # 结构化父链。根节点本身不进 matches，所以 levels 至少一层——
    # 单层也有效（= 按 type+序号在窗口根下定位），不要丢弃。
    selector["path_levels"] = [dict(level) for level in levels]
    selector["index"] = chosen
    selector["rect"] = dict(node.get("rect") or selector["rect"])
    selector["class_name"] = node.get("class_name") or selector["class_name"]
    selector["match_count"] = len(matches)
    selector["is_password"] = bool(node.get("is_password"))
    return selector


# --------------------------------------------------------------------------
# 选择器 → locate（档位级联）
# --------------------------------------------------------------------------

#: 能从 ``selector_to_locate`` 拿到的档位，从稳到脆。
SELECTOR_TIERS = ("automation_id", "name", "path", "point")


def _strip_dynamic_text(name: str) -> str:
    """把 name 里的用户键入文本剥掉，留下稳定的那一段。

    ``未命名 - 记事本`` / ``a.txt - 记事本`` 这类标题随用户输入变化，
    直接固化进 locate 第二次回放就失配，所以截到 ``" - "`` 之前并丢弃
    ``未命名`` / ``无标题`` 这类占位名。
    """
    text = (name or "").strip()
    if " - " in text:
        text = text.split(" - ", 1)[0].strip()
    lowered = text.lower()
    if lowered in {"未命名", "无标题", "untitled", "新建文本文档"}:
        return ""
    return text


def _strip_typed_text(selector: Mapping[str, Any], typed: str) -> Mapping[str, Any]:
    """把「就是用户刚键入的那段文本」从 name 里去掉。

    编辑框的 name 常常等于它当前的内容（记事本正文、搜索框关键字），
    这类 name 一参数化就永久失配：第一次录制记下 ``hello``，回放时
    locate 找 ``hello`` 而控件里已经是别的内容。所以只要 name 与本次
    键入的文本互相包含，就当它是动态文本，丢弃 name 档。
    """
    name = str(selector.get("name") or "").strip()
    payload = (typed or "").strip()
    if not name or not payload:
        return selector
    compact_name = "".join(name.split())
    compact_payload = "".join(payload.split())
    if not compact_name or not compact_payload:
        return selector
    if compact_name in compact_payload or compact_payload in compact_name:
        sanitised = dict(selector)
        sanitised["name"] = ""
        sanitised["name_stripped"] = name
        return sanitised
    return selector


def _unparameterised_values(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """列出「录进去但没参数化」的文本值，提醒它们被写死进 adapter。

    返回形如 ``["第 2 步 set_text: hello", ...]`` 的人类可读提示。
    """
    hits: list[str] = []
    for position, step in enumerate(steps):
        if step.get("_parameterised"):
            continue
        action = str(step.get("action") or "")
        if action not in ("set_text", "type_text", "press_key"):
            continue
        value = step.get("text", step.get("keys", ""))
        label = f"第 {int(step.get('_index', position)) + 1} 步 {action}"
        hits.append(f"{label}: {str(value)[:60]!r}")
    return hits


def selector_to_locate(selector: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """把选择器翻译成 locate 块，返回 ``(locate, warning)``。

    档位级联：``automation_id`` → ``name + control_type + class_name`` →
    父链 ``path`` → 无（退坐标，标 fragile）。同时把能想到的更稳的维度都写进
    同一个 locate，回放时引擎按优先级逐个试，缺一档就降下一档。
    """
    automation_id = str(selector.get("automation_id") or "")
    raw_name = str(selector.get("name") or "")
    control_type = str(selector.get("control_type") or "")
    class_name = str(selector.get("class_name") or "")
    index = int(selector.get("index") or 0)
    levels = selector.get("path_levels") or []

    locate: dict[str, Any] = {}

    if automation_id:
        locate["automation_id"] = automation_id
        if control_type:
            locate["control_type"] = control_type
        if class_name:
            locate["class_name"] = class_name

    name = _strip_dynamic_text(raw_name)
    if name:
        locate.setdefault("name", name)
        if control_type:
            locate["control_type"] = control_type
        if class_name:
            locate["class_name"] = class_name
        if index:
            locate["index"] = index

    if levels:
        locate["path"] = [dict(level) for level in levels]

    if "automation_id" in locate or "name" in locate or "path" in locate:
        return locate, None

    return {}, "该步没有 automation_id / name / 父链，只能按坐标回放（fragile）"


# --------------------------------------------------------------------------
# 执行 + 记录
# --------------------------------------------------------------------------


def execute_action(client: UiaClient, action: str, args: Mapping[str, Any]) -> dict:
    """按动作名调用 UIA 客户端，返回该动作的 ``data``。"""
    window = str(args.get("window") or "")
    if not window:
        raise SessionError("缺少 --window", code="INVALID_ARGUMENT")
    pid = args.get("pid")
    index = int(args.get("index") or 0)
    common = {
        "name": args.get("name"),
        "automation_id": args.get("automation_id"),
        "control_type": args.get("control_type"),
        "class_name": args.get("class_name"),
        "index": index,
        "pid": pid,
    }

    if action == "list_windows":
        return {"windows": client.list_windows()}
    if action == "inspect_window":
        return client.inspect_window(
            window,
            pid=pid,
            max_depth=args.get("max_depth"),
            include_disabled=args.get("include_disabled"),
        )
    if action == "click":
        return client.click_control(
            window, force_coordinates=bool(args.get("coordinates", False)), **common
        )
    if action == "set_text":
        return client.set_text(window, str(args.get("text") or ""), mode=args.get("mode", "auto"), **common)
    if action == "read_value":
        return client.read_value(
            window,
            snapshot=bool(args.get("snapshot", False)),
            max_rows=int(args.get("max_rows") or 0),
            **common,
        )
    if action == "press_key":
        return client.press_key(window, str(args.get("keys") or ""), **common)
    if action == "type_text":
        return client.type_text(window, str(args.get("text") or ""), **common)
    if action == "wait":
        ms = int(args.get("ms") or 0)
        time.sleep(ms / 1000.0)
        return {"waited_ms": ms}
    raise SessionError(f"不支持的动作 {action!r}", code="SESSION_UNSUPPORTED_ACTION")


def resolve_window_meta(
    client: UiaClient, window: str, pid: int | None = None
) -> dict[str, Any]:
    """把 ``--window`` 解析成窗口元数据（title / pid / class_name）。

    固化成 adapter 时要用 ``window_class`` 或 ``window_title_contains`` 做 target，
    所以录制时先记下来；解析失败就退回用户给的原始标题（仍然可用）。
    """
    fallback = {"title": window, "pid": pid, "class_name": ""}
    try:
        windows = client.list_windows()
    except UiaError:
        return fallback
    needle = window.casefold()
    matches = [
        item
        for item in windows
        if needle in str(item.get("title") or "").casefold()
        and (pid is None or item.get("pid") == pid)
    ]
    if not matches:
        return fallback
    chosen = matches[0]
    return {
        "title": chosen.get("title") or window,
        "pid": chosen.get("pid", pid),
        "class_name": chosen.get("class_name") or "",
    }


def capture_step(
    client: UiaClient,
    session: Session,
    action: str,
    args: Mapping[str, Any],
    *,
    max_depth: int = 8,
) -> dict[str, Any]:
    """执行一个动作并把结果（含选择器快照）追加进 session。"""
    data = execute_action(client, action, args)
    return record_executed_step(
        client, session, action, args, data, max_depth=max_depth
    )


def record_executed_step(
    client: UiaClient,
    session: Session,
    action: str,
    args: Mapping[str, Any],
    data: Any,
    *,
    max_depth: int = 8,
) -> dict[str, Any]:
    """已经执行完的动作：只做选择器快照并写入 session。

    CLI 的 ``--record`` 走这条路径——原语命令自己执行，录制器负责旁路记账，
    避免为了录制把动作跑两遍。
    """
    window = {
        "title": args.get("window"),
        "pid": args.get("pid") or session.window.get("pid"),
        "class_name": session.window.get("class_name") or "",
    }
    control = data.get("control") if isinstance(data, dict) else None
    selector = snapshot_selector(
        client,
        window,
        control=control if isinstance(control, dict) else None,
        located_by=(data or {}).get("located_by") if isinstance(data, dict) else None,
        max_depth=max_depth,
    )
    if not selector.get("name") and not selector.get("automation_id"):
        # read_value 的窗口快照 / wait 这类没有控件：留空选择器即可
        selector["method"] = (data or {}).get("source") if isinstance(data, dict) else None

    typed = str(args.get("text") or "")
    if typed:
        selector = dict(_strip_typed_text(selector, typed))

    # 隐私硬保护：密码框的文本一律不落盘，改记成参数占位由用户回放时传值。
    secret = bool(selector.get("is_password")) or bool(
        isinstance(control, dict) and control.get("is_password")
    )
    recorded_args = dict(args)
    if secret and action in ("set_text", "type_text") and "text" in recorded_args:
        recorded_args["text"] = ""
    if secret:
        selector["secret"] = True

    step = {
        "action": normalise_action(action),
        "args": {key: value for key, value in recorded_args.items() if value is not None},
        "selector": selector,
        "method": (data or {}).get("method") if isinstance(data, dict) else None,
        "located_by": selector.get("located_by") or "",
        "ok": True,
        "result": _redact_secret(_trim_result(data)) if secret else _trim_result(data),
    }
    return session.append(step)


def _redact_secret(data: Any) -> Any:
    """密码框的操作结果里，value 一律抹掉。"""
    if isinstance(data, dict):
        redacted = dict(data)
        for key in ("value", "text", "read_back"):
            if key in redacted:
                redacted[key] = "<secret>"
        return redacted
    return data


def _trim_result(data: Any, *, limit: int = 4000) -> Any:
    """录制文件不该被控件树撑爆：超长结果截断并标注。"""
    try:
        text = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError):  # pragma: no cover - 防御
        return {"_unserialisable": True}
    if len(text) <= limit:
        return data
    if isinstance(data, dict):
        trimmed = {k: v for k, v in data.items() if k not in ("windows", "window")}
        trimmed["_truncated"] = True
        return trimmed
    return {"_truncated": True}


# --------------------------------------------------------------------------
# 交互式录制循环
# --------------------------------------------------------------------------


def parse_interactive(command_line: str) -> tuple[str, dict[str, Any]]:
    """把一行交互命令解析成 ``(action, args)``。"""
    tokens = shlex.split(command_line.strip())
    if not tokens:
        raise SessionError("空命令", code="SESSION_COMMAND")
    head = tokens[0].lower()
    if head not in COMMAND_ALIASES:
        raise SessionError(
            f"未知命令 {head!r}，可用: {', '.join(sorted(set(COMMAND_ALIASES)))}",
            code="SESSION_COMMAND",
        )
    action = COMMAND_ALIASES[head]
    args: dict[str, Any] = {}
    positional: list[str] = []
    tokens = tokens[1:]
    position = 0
    while position < len(tokens):
        token = tokens[position]
        position += 1
        if token.startswith("--"):
            key, sep, value = token[2:].partition("=")
            key = key.replace("-", "_")
            if sep:
                args[key] = value
            elif position < len(tokens) and not tokens[position].startswith("--"):
                # ``--name 保存`` 这种分开写的形式
                args[key] = tokens[position]
                position += 1
            else:
                args[key] = True
        else:
            positional.append(token)

    if action in ("press_key", "type_text") and positional:
        args["text" if action == "type_text" else "keys"] = " ".join(positional)
    elif action == "wait" and positional:
        args["ms"] = positional[0]
    elif action == "inspect_window" and positional:
        args["max_depth"] = positional[0]
    elif positional:
        args["text"] = " ".join(positional)

    for numeric in ("index", "pid", "max_depth", "ms", "max_rows"):
        if numeric in args and isinstance(args[numeric], str):
            try:
                args[numeric] = int(args[numeric])
            except ValueError as exc:
                raise SessionError(f"--{numeric} 需要整数", code="SESSION_COMMAND") from exc
    return action, args


def run_interactive(
    client: UiaClient,
    session: Session,
    *,
    window: str,
    pid: int | None = None,
    max_depth: int = 8,
    stdin: Iterable[str] | None = None,
    echo=print,
) -> dict[str, Any]:
    """纯 stdin 的录制循环；每条命令执行成功后立刻写入 session。"""
    import sys

    lines = stdin if stdin is not None else sys.stdin
    recorded = 0
    echo(f"录制中：窗口 {window!r} → {session.path}")
    echo("输入 help 查看命令，quit 结束。")
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("help", "?"):
            echo(_HELP)
            continue
        if line in ("quit", "exit", "q"):
            break
        if line == "undo":
            removed = session.undo()
            echo(f"已撤销：{removed.get('action') if removed else '（无可撤销步骤）'}")
            continue
        if line == "save":
            echo(f"已保存：{session.save()}")
            continue
        try:
            action, extra = parse_interactive(line)
            args = {"window": window, "pid": pid, **extra}
            step = capture_step(client, session, action, args, max_depth=max_depth)
        except (SessionError, UiaError) as exc:
            code = getattr(exc, "code", "ERROR")
            echo(json.dumps(fail(code, str(exc)), ensure_ascii=False))
            continue
        recorded += 1
        echo(
            json.dumps(
                {
                    "ok": True,
                    "step": step["index"],
                    "action": step["action"],
                    "located_by": step["located_by"],
                    "method": step["method"],
                    "selector": {
                        key: step["selector"][key]
                        for key in ("automation_id", "name", "control_type", "index")
                    },
                },
                ensure_ascii=False,
            )
        )

    saved = session.save()
    return {
        "ok": True,
        "data": {
            "session": str(saved),
            "steps": len(session.steps),
            "recorded_this_run": recorded,
        },
    }


# --------------------------------------------------------------------------
# session → adapter 草稿
# --------------------------------------------------------------------------

def _point_from_rect(rect: Mapping[str, Any] | None) -> dict[str, int] | None:
    if not rect:
        return None
    try:
        left = int(rect["left"])
        top = int(rect["top"])
        width = int(rect["width"])
        height = int(rect["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return {"x": left + width // 2, "y": top + height // 2}


def _clean_title(title: str) -> str:
    cleaned = title.strip()
    while cleaned.startswith("*"):
        cleaned = cleaned[1:].strip()
    if " - " in cleaned:
        cleaned = cleaned.rsplit(" - ", 1)[0].strip()
    return cleaned


def build_adapter_draft(
    session: Session,
    *,
    tool: str,
    adapter_name: str | None = None,
    description: str | None = None,
    parametrize: Mapping[int, str] | None = None,
    window_class: str | None = None,
    window_title_contains: str | None = None,
    redact_defaults: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """把 session 固化成 adapter 文档（dict），返回 ``(doc, warnings)``。

    ``redact_defaults`` 打开后：所有参数的 ``default`` 置空，且未参数化的
    字面量文本（set_text / type_text / press_key 的值）替换成空串并告警——
    分享 adapter 时不会把录制当下键入的内容带出去。
    """
    warnings: list[str] = []
    parametrize = dict(parametrize or {})

    steps: list[dict[str, Any]] = []
    params: list[dict[str, Any]] = []
    declared: dict[str, dict[str, Any]] = {}

    for step in session.steps:
        action = normalise_action(str(step.get("action") or ""))
        if action in NON_FLOW_ACTIONS:
            warnings.append(f"第 {step.get('index', 0) + 1} 步是 {action}，属于探查，已跳过")
            continue
        args = step.get("args") or {}
        selector = step.get("selector") or {}
        locate, warn = selector_to_locate(selector)
        index = int(step.get("index") or 0)
        secret = bool(selector.get("secret"))

        out: dict[str, Any] = {"action": action, "_index": index}
        # 只有需要定位控件的动作才关心选择器质量；wait 之类没有选择器很正常
        if warn and action in _LOCATING_ACTIONS:
            warnings.append(f"第 {index + 1} 步：{warn}")
        fragile_point = False

        if action in _LOCATING_ACTIONS:
            if locate:
                out["locate"] = locate
            elif action == "click":
                point = _point_from_rect(selector.get("rect"))
                if point:
                    out["point"] = point
                    fragile_point = True
                else:
                    warnings.append(
                        f"第 {index + 1} 步（click）既没有选择器也没有可用矩形，已跳过"
                    )
                    continue

        if action in ("set_text", "type_text"):
            text = args.get("text", "")
            param = parametrize.get(index)
            if secret and not param:
                # 密码框：录制时文本已被抹掉，没有东西可写死，只能参数化
                param = f"secret_{index + 1}"
                warnings.append(
                    f"第 {index + 1} 步是密码框，文本未记录，已参数化为 {{{{{param}}}}}"
                )
            if param:
                out["text"] = f"{{{{{param}}}}}"
                out["_parameterised"] = True
                declared.setdefault(
                    param,
                    {
                        "name": param,
                        "type": "str",
                        "description": f"第 {index + 1} 步写入的"
                        + ("密码（录制时未记录，需回放时提供）" if secret else "文本"),
                        "required": True,
                        "default": None,
                    },
                )
            else:
                out["text"] = text
        elif action == "press_key":
            keys = args.get("keys", "")
            param = parametrize.get(index)
            if param:
                out["keys"] = f"{{{{{param}}}}}"
                out["_parameterised"] = True
                declared.setdefault(
                    param,
                    {
                        "name": param,
                        "type": "str",
                        "description": f"第 {index + 1} 步发送的按键",
                        "required": True,
                        "default": None,
                    },
                )
            else:
                out["keys"] = keys
        elif action == "wait":
            ms = args.get("ms", 0)
            param = parametrize.get(index)
            if param:
                # 参数化必须落到 step 上：只声明参数却不写占位符，
                # 回放时等待时长仍是被写死的录制值，参数形同虚设。
                out["ms"] = f"{{{{{param}}}}}"
                out["_parameterised"] = True
                declared.setdefault(
                    param,
                    {
                        "name": param,
                        "type": "int",
                        "description": f"第 {index + 1} 步等待的毫秒数",
                        "required": True,
                        "default": None,
                    },
                )
            else:
                out["ms"] = int(ms)
        elif action == "read_value":
            # 列表按行读取的行数是固化层里唯一值得参数化的数字：
            # 「搜一下看前几条」比「永远返回录制时的 5 行」有用得多。
            max_rows = args.get("max_rows")
            param = parametrize.get(index)
            if max_rows:
                if param:
                    out["max_rows"] = f"{{{{{param}}}}}"
                    out["_parameterised"] = True
                    declared.setdefault(
                        param,
                        {
                            "name": param,
                            "type": "int",
                            "description": f"第 {index + 1} 步最多读取的行数",
                            "required": False,
                            "default": int(max_rows),
                        },
                    )
                else:
                    out["max_rows"] = int(max_rows)
        if fragile_point:
            out["_fragile"] = True
        steps.append(out)

    for item in parametrize:
        if item not in {int(step.get("index") or 0) for step in session.steps}:
            warnings.append(f"--parametrize {item} 超出台本范围，已忽略")

    # 未参数化的文本值会被写死进 adapter：明确列出来，提醒用户按需 --parametrize。
    literal = _unparameterised_values(steps)
    if literal:
        if redact_defaults:
            warnings.append(
                "已按 --redact-defaults 抹掉未参数化的文本值: " + "; ".join(literal)
            )
            for step in steps:
                if step.get("_parameterised"):
                    continue
                for key in ("text", "keys"):
                    if key in step:
                        step[key] = ""
        else:
            warnings.append(
                "以下值未被参数化，会写死进 adapter（需要可变请用 --parametrize N=参数名）: "
                + "; ".join(literal)
            )

    params = [declared[name] for name in declared]
    if redact_defaults:
        for param in params:
            param["default"] = None

    if not steps:
        raise SessionError("session 里没有可固化的步骤", code="SESSION_EMPTY")

    window = session.window or {}
    target: dict[str, Any] = {}
    class_name = window_class or (window.get("class_name") or "")
    if class_name:
        target["window_class"] = class_name
    title_hint = window_title_contains or (
        _clean_title(str(window.get("title") or "")) if not class_name else ""
    )
    if title_hint:
        target["window_title_contains"] = title_hint
    if not target:
        raise SessionError("无法推断窗口特征，请提供 --window-class", code="SESSION_INVALID")

    name = adapter_name or _slug(tool) or "recorded"
    # 内部标记（_index / _parameterised / _fragile）不进 adapter 文档，
    # 但 _fragile 要给 dump_adapter_yaml 渲染注释，所以保留到渲染前再剥。
    public_steps = [
        {key: value for key, value in step.items() if not key.startswith("_") or key == "_fragile"}
        for step in steps
    ]
    doc = {
        "adapter": {
            "name": name,
            "version": "1.0",
            "description": description or f"由录制 session 固化：{session.path.name}",
            "target": target,
        },
        "tools": [
            {
                "name": tool,
                "description": description or f"{name} 的录制流程",
                "params": params,
                "returns": {"type": "json", "description": "最后一步的返回值"},
                "steps": public_steps,
            }
        ],
    }
    return doc, warnings


def _slug(value: str) -> str:
    out = []
    for char in value.lower():
        if char.isalnum():
            out.append(char)
        elif out and out[-1] != "_":
            out.append("_")
    return "".join(out).strip("_")


# --------------------------------------------------------------------------
# 极简 YAML 输出（只为 adapter 草稿服务，避免引入写死的 dump 顺序）
# --------------------------------------------------------------------------


def _scalar(value: Any, *, force_string: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if not force_string and isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if force_string and text and _looks_like_non_string(text):
        # 纯数字的 AutomationId（Everything 的 ``10007``）不加引号会被 YAML
        # 读成 int，和 UIA 返回的字符串对不上，整档定位就失效了。
        return json.dumps(text, ensure_ascii=False)
    if text == "" or any(char in text for char in ":#{}[],&*?|-<>=!%@`\"'\n\t") or text.strip() != text:
        return json.dumps(text, ensure_ascii=False)
    if text.lower() in ("true", "false", "null", "~", "yes", "no"):
        return json.dumps(text, ensure_ascii=False)
    return text


_NUMBER_RE = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")


def _looks_like_non_string(text: str) -> bool:
    """YAML 会不会把这段文本解析成 int / float / bool / null。"""
    if text.lower() in ("true", "false", "null", "~", "yes", "no"):
        return True
    return bool(_NUMBER_RE.fullmatch(text))


def dump_adapter_yaml(doc: Mapping[str, Any]) -> str:
    """把 adapter 文档渲染成带注释的 YAML 文本。"""
    lines: list[str] = [
        "# 由 appport-bridge 录制器自动生成（capture 模式）。",
        "# 跑 `appport-bridge validate -a <本文件>` 校验，`appport-bridge run <工具名> -a <本文件>` 回放。",
        "",
    ]
    adapter = doc.get("adapter") or {}
    lines.append("adapter:")
    for key in ("name", "version", "description"):
        if key in adapter:
            lines.append(f"  {key}: {_scalar(adapter[key])}")
    if adapter.get("target"):
        lines.append("  target:")
        for key, value in adapter["target"].items():
            lines.append(f"    {key}: {_scalar(value)}")
    lines.append("")
    tools = doc.get("tools") or [{}]
    tool = tools[0]
    lines.append("tools:")
    lines.append(f"  - name: {_scalar(tool.get('name', 'tool'))}")
    lines.append(f"    description: {_scalar(tool.get('description', ''))}")
    params = tool.get("params") or []
    if params:
        lines.append("    params:")
        for param in params:
            lines.append(f"      - name: {_scalar(param['name'])}")
            lines.append(f"        type: {_scalar(param.get('type', 'str'))}")
            lines.append(f"        description: {_scalar(param.get('description', ''))}")
            lines.append(f"        required: {_scalar(bool(param.get('required')))}")
            lines.append(f"        default: {_scalar(param.get('default'))}")
    else:
        lines.append("    params: []")
    returns = tool.get("returns") or {}
    lines.append("    returns:")
    lines.append(f"      type: {_scalar(returns.get('type', 'json'))}")
    lines.append(f"      description: {_scalar(returns.get('description', ''))}")
    lines.append("    steps:")
    for step in tool.get("steps") or []:
        fragile = bool(step.get("_fragile"))
        action = step["action"]
        lines.append(f"      - action: {_scalar(action)}")
        if fragile:
            point = step.get("point") or {}
            lines.append(
                "        # ⚠️ fragile：没有 automation_id / name，按窗口内坐标"
                f" ({point.get('x')},{point.get('y')}) 回放；窗口尺寸、DPI 或布局一变就会点错。"
            )
        if step.get("locate"):
            lines.append("        locate:")
            for key, value in step["locate"].items():
                if key == "path" and isinstance(value, list):
                    lines.append("          path:")
                    for level in value:
                        control_type = _scalar(level.get("control_type", ""), force_string=True)
                        position = int(level.get("index", 0))
                        lines.append(
                            f"            - {{control_type: {control_type}, index: {position}}}"
                        )
                    continue
                lines.append(
                    f"          {key}: {_scalar(value, force_string=key != 'index')}"
                )
        if step.get("point"):
            point = step["point"]
            lines.append(f"        point: {{x: {int(point['x'])}, y: {int(point['y'])}}}")
        for key in ("text", "keys", "ms", "max_rows"):
            if key in step:
                lines.append(f"        {key}: {_scalar(step[key])}")
    return "\n".join(lines) + "\n"
