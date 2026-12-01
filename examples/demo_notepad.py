"""真机演示：用 AppPort Bridge 的「语义工具」驱动 Windows 记事本。

演示走的是 0.2 的声明式路线：模型只看见 ``write_note`` / ``read_note`` /
``clear_note`` 这类语义工具，UIA 原语（list_windows / inspect_window）只在
内部使用，用来说明"为什么这么点"。

流程（每一步都打印统一 JSON 包装，便于贴进汇报）::

    1. 启动记事本（打开一个临时 .txt，避免碰用户已有文档）
    2. list_windows（原语）找到窗口与 pid
    3. inspect_window（原语，深度 2）打印控件树摘要
    4. run write_note（语义工具）写入一段文字
    5. run read_note（语义工具）读回，与期望比对
    6. run clear_note（语义工具）清空
    7. 关闭记事本并清理临时文件

运行::

    python examples/demo_notepad.py
    python examples/demo_notepad.py --config config.toml --keep-open
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 允许直接从仓库根目录运行（未安装为包时）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from appport_bridge.config import load_config  # noqa: E402
from appport_bridge.solidify import AdapterRunner, load_adapter  # noqa: E402
from appport_bridge.tools import run_tool  # noqa: E402
from appport_bridge.uia import UiaClient  # noqa: E402

ADAPTER_PATH = Path(__file__).resolve().parents[1] / "adapters" / "notepad.yaml"
DEMO_TEXT = "AppPort Bridge 真机演示：Hello from a semantic tool!"


def emit(label: str, envelope: dict) -> None:
    """Print one step as a JSON block prefixed with the step name."""
    print(f"--- {label} ---")
    print(json.dumps(envelope, ensure_ascii=False, default=str))
    sys.stdout.flush()


def summarise_tree(node: dict) -> dict:
    """Count controls by type instead of dumping the whole tree."""
    counts: dict[str, int] = {}
    total = 0
    stack = [node]
    while stack:
        current = stack.pop()
        total += 1
        kind = str(current.get("control_type") or "?")
        counts[kind] = counts.get(kind, 0) + 1
        stack.extend(current.get("children") or [])
    return {
        "total_controls": total,
        "by_type": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
        "root": {
            key: node.get(key)
            for key in ("control_type", "name", "automation_id", "rect")
        },
    }


def wait_for_window(config, title: str, timeout: float = 10.0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.25)
        listed = run_tool("list_windows", {}, config=config)
        if not listed.get("ok"):
            emit("1. list_windows", listed)
            return None
        matches = [
            item
            for item in listed["data"]["windows"]
            if title.lower() in (item.get("title") or "").lower()
        ]
        if matches:
            return {"window": matches[0], "checked": len(listed["data"]["windows"])}
    return None


def _kill(pid: int | None) -> None:
    if not pid:
        return
    subprocess.run(
        ["taskkill", "/F", "/PID", str(pid)],
        capture_output=True,
        check=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AppPort Bridge 语义工具演示")
    parser.add_argument("--config", default=None, help="config.toml 路径")
    parser.add_argument(
        "--keep-open", action="store_true", help="演示结束后不关闭记事本（调试用）"
    )
    args = parser.parse_args(argv)

    config, warnings = load_config(args.config)
    for warning in warnings:
        print(f"[appport-bridge] 配置警告: {warning}", file=sys.stderr)

    workdir = Path(tempfile.mkdtemp(prefix="appport-demo-"))
    document = workdir / "appport-demo.txt"
    document.write_text("", encoding="utf-8")

    process = subprocess.Popen(["notepad.exe", str(document)])
    window_pid: int | None = None
    failures = 0
    exit_code = 0
    try:
        found = wait_for_window(config, document.name)
        if found is None:
            emit(
                "1. list_windows",
                {
                    "ok": False,
                    "error": {
                        "code": "WINDOW_NOT_FOUND",
                        "message": f"等待 {document.name} 窗口超时",
                    },
                },
            )
            return 1
        window_pid = found["window"].get("pid")
        emit("1. list_windows", {"ok": True, "data": found})

        inspected = run_tool(
            "inspect_window",
            {"window": document.name, "max_depth": 2},
            config=config,
        )
        if inspected.get("ok"):
            payload = inspected["data"]
            emit(
                "2. inspect_window",
                {
                    "ok": True,
                    "data": {
                        "backend": payload.get("backend"),
                        "max_depth": payload.get("max_depth"),
                        "summary": summarise_tree(payload["window"]),
                    },
                },
            )
        else:
            failures += 1
            emit("2. inspect_window", inspected)

        adapter = load_adapter(ADAPTER_PATH)
        # Win11 记事本会把上次会话的标签页一起恢复，同一个 pid 下可能有多个
        # "*.txt - Notepad" 窗口；用 pid + 文件名子串一起锁定这一次的文档。
        runner = AdapterRunner(
            UiaClient(config),
            adapter,
            window_override={
                "pid": window_pid,
                "window_title_contains": document.name,
            },
        )

        written = runner.run("write_note", {"text": DEMO_TEXT})
        emit("3. write_note", written)
        if not written.get("ok"):
            failures += 1

        readback = runner.run("read_note", {})
        emit("4. read_note", readback)
        actual = (readback.get("data") or {}).get("result", {}).get("value")
        verified = bool(readback.get("ok")) and actual == DEMO_TEXT
        if not verified:
            failures += 1
        emit(
            "5. verify",
            {
                "ok": verified,
                "data": {"expected": DEMO_TEXT, "actual": actual, "match": verified},
            },
        )

        cleared = runner.run("clear_note", {})
        emit("6. clear_note", cleared)
        if not cleared.get("ok"):
            failures += 1
    finally:
        if args.keep_open:
            print("--- 7. cleanup ---")
            print(
                json.dumps(
                    {"ok": True, "data": {"kept_open": True, "pid": window_pid}},
                    ensure_ascii=False,
                )
            )
        else:
            try:
                process.terminate()
            except Exception:  # pragma: no cover - already gone
                pass
            _kill(window_pid)
            time.sleep(0.5)
            document.unlink(missing_ok=True)
            try:
                workdir.rmdir()
            except OSError:  # pragma: no cover - leftover files
                pass
            print("--- 7. cleanup ---")
            print(
                json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "closed_pid": window_pid or process.pid,
                            "launcher_pid": process.pid,
                        },
                    },
                    ensure_ascii=False,
                )
            )
        exit_code = 0 if failures == 0 else 1

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
