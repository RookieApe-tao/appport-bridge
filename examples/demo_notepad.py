"""真机演示：用 AppPort Bridge 驱动 Windows 记事本。

流程（每一步都打印统一 JSON 包装，便于贴进汇报）::

    1. 启动记事本（打开一个临时 .txt，避免碰用户已有文档）
    2. list_windows 找到它的窗口
    3. inspect_window 输出控件树
    4. set_text 写入一段文字（ValuePattern 快速通道）
    5. read_value 读回校验
    6. 关闭记事本并清理临时文件

运行::

    python examples/demo_notepad.py
    python examples/demo_notepad.py --config config.toml

注意：本脚本会在真实桌面上操作鼠标键盘，请先把手从鼠标上拿开。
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
from appport_bridge.tools import run_tool  # noqa: E402

DEMO_TEXT = "AppPort Bridge 真机演示：Hello from an MCP tool!"


def emit(step: str, envelope: dict) -> None:
    """Print one step as a JSON line prefixed with the step name."""
    payload = json.dumps(envelope, ensure_ascii=False, default=str)
    print(f"--- {step} ---")
    print(payload)
    sys.stdout.flush()


def start_notepad(path: Path) -> subprocess.Popen:
    process = subprocess.Popen(["notepad.exe", str(path)])
    return process


def close_target(window_pid: int | None, launcher: subprocess.Popen) -> list[int]:
    """Terminate the process that actually owns the window.

    Win11 记事本启动时可能把打开请求转交给已存在（或被系统托管）的进程，
    ``Popen.pid`` 不一定是窗口所属进程。优先用 ``list_windows`` 报出的 pid，
    找不到时退回启动器 pid。
    """
    pids = [pid for pid in (window_pid, launcher.pid) if pid]
    unique: list[int] = []
    for pid in pids:
        if pid not in unique:
            unique.append(pid)
    for pid in unique:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AppPort Bridge 记事本真机演示")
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

    process = start_notepad(document)
    window_title = document.name
    window_pid: int | None = None
    failures = 0
    try:
        # 记事本冷启动需要一点时间，轮询等到窗口出现
        found = None
        for _ in range(40):
            time.sleep(0.25)
            listed = run_tool("list_windows", {}, config=config)
            if not listed.get("ok"):
                emit("1. list_windows", listed)
                return 1
            matches = [
                item
                for item in listed["data"]["windows"]
                if window_title.lower() in (item.get("title") or "").lower()
            ]
            if matches:
                found = matches[0]
                window_pid = found.get("pid")
                break
        if found is None:
            emit(
                "1. list_windows",
                {
                    "ok": False,
                    "error": {
                        "code": "WINDOW_NOT_FOUND",
                        "message": f"等待 {window_title} 窗口超时",
                    },
                },
            )
            return 1
        emit(
            "1. list_windows",
            {"ok": True, "data": {"window": found, "checked": len(listed["data"]["windows"])}},
        )

        inspected = run_tool(
            "inspect_window",
            {"window": window_title, "max_depth": 2},
            config=config,
        )
        emit("2. inspect_window", inspected)
        if not inspected.get("ok"):
            failures += 1

        written = run_tool(
            "set_text",
            {"window": window_title, "text": DEMO_TEXT, "mode": "value"},
            config=config,
        )
        emit("3. set_text", written)
        if not written.get("ok"):
            failures += 1

        readback = run_tool("read_value", {"window": window_title}, config=config)
        emit("4. read_value", readback)
        actual = (readback.get("data") or {}).get("value")
        verified = readback.get("ok") and actual == DEMO_TEXT
        emit(
            "5. verify",
            {
                "ok": verified,
                "data": {
                    "expected": DEMO_TEXT,
                    "actual": actual,
                    "match": verified,
                },
            },
        )
        if not verified:
            failures += 1
    finally:
        if not args.keep_open:
            try:
                process.terminate()
            except Exception:  # pragma: no cover - already gone
                pass
            # 记事本可能弹出“是否保存”对话框，直接结束进程最稳。
            # 优先按 list_windows 报出的窗口 pid 结束，避免留下窗口。
            closed = close_target(window_pid, process)
            time.sleep(0.5)
            document.unlink(missing_ok=True)
            try:
                workdir.rmdir()
            except OSError:  # pragma: no cover - leftover files
                pass
            print("--- 6. cleanup ---")
            print(
                json.dumps(
                    {"ok": True, "data": {"closed_pid": process.pid, "closed": closed}},
                    ensure_ascii=False,
                )
            )

    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
