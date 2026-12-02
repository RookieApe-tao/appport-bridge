"""多软件真机兼容性套件：对每个目标跑同一条核心链路。

每个 probe 都走 ``list_windows → inspect_window → 点击/键入 → read_value``，
输出的 JSON 步骤就是 ``docs/compatibility.md`` 里引用的实测证据。

用法::

    python scripts/compat_suite.py all
    python scripts/compat_suite.py calc
    python scripts/compat_suite.py wt

只用于人工验收，不参与 pytest；被测软件在 probe 结束时会被关闭。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from appport_bridge.config import load_config  # noqa: E402
from appport_bridge.diagnostics import (  # noqa: E402
    MIN_EXPECTED_NODES,
    count_nodes,
    plm_hint,
    suspended_processes,
)
from appport_bridge.tools import run_tool  # noqa: E402

EVERYTHING_EXE = r"C:\Program Files\Everything\Everything.exe"
PUBLIC_DIR = Path(r"C:\Users\Public")


# --------------------------------------------------------------------------
# 公共工具
# --------------------------------------------------------------------------


def emit(step: str, envelope: dict) -> None:
    print(f"  --- {step} ---")
    print("  " + json.dumps(envelope, ensure_ascii=False, default=str))
    sys.stdout.flush()


def windows_matching(config, *, class_name: str | None = None, needle: str = "") -> list[dict]:
    """按类名 / 标题子串过滤当前窗口列表。"""
    listed = run_tool("list_windows", {}, config=config)
    if not listed.get("ok"):
        return []
    result = []
    for item in listed["data"]["windows"]:
        if class_name is not None and item.get("class_name") != class_name:
            continue
        if needle and needle.lower() not in (item.get("title") or "").lower():
            continue
        result.append(item)
    return result


def wait_window(
    config,
    needle: str,
    tries: int = 60,
    class_name: str | None = None,
) -> dict | None:
    """等窗口出现；needle 为空时只按类名匹配。要求窗口有非零宽高。"""
    for _ in range(tries):
        time.sleep(0.25)
        for item in windows_matching(config, class_name=class_name, needle=needle):
            if item["rect"]["width"] > 0:
                return item
    return None


def kill(process: subprocess.Popen | None) -> None:
    if process is None:
        return
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(process.pid)],
        capture_output=True,
        check=False,
    )


def kill_image(image_name: str) -> None:
    """按镜像名兜底结束进程。

    UWP / MSIX 应用（计算器、画图）里 ``calc.exe``、``mspaint.exe`` 只是启动器，
    真正持有窗口的是 ``CalculatorApp.exe`` / ``ApplicationFrameHost.exe``，
    杀掉启动器的 pid 根本关不掉窗口。
    """
    subprocess.run(
        ["taskkill", "/F", "/IM", image_name],
        capture_output=True,
        check=False,
    )


def close_window_gracefully(item: dict) -> bool:
    """向窗口发 WM_CLOSE，返回是否发出。

    比 taskkill 温和：ApplicationFrameHost 可能是多个 UWP 窗口共用的宿主，
    直接杀进程会连累别的应用；先请求窗口自己关闭。
    """
    try:  # pragma: no cover - 依赖 pywin32，缺失时退回 taskkill
        import win32con
        import win32gui
        import win32process
    except ImportError:  # pragma: no cover
        return False

    title = item.get("title") or ""
    class_name = item.get("class_name") or ""
    pid = item.get("pid")
    matched: list[int] = []

    def _enum(hwnd, _extra) -> None:  # pragma: no cover - 真机路径
        if not win32gui.IsWindowVisible(hwnd):
            return
        if title and win32gui.GetWindowText(hwnd) != title:
            return
        if class_name and win32gui.GetClassName(hwnd) != class_name:
            return
        if pid and win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        matched.append(hwnd)

    win32gui.EnumWindows(_enum, None)
    for hwnd in matched:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    return bool(matched)


def close_windows(
    config,
    *,
    needle: str = "",
    class_name: str | None = None,
    attempts: int = 3,
) -> dict:
    """按 ``list_windows`` 报出的窗口收尾，返回清理报告。

    先发 WM_CLOSE，窗口还在就 taskkill 掉**窗口所属的 pid**（不是启动器 pid）。
    这样即使 UWP 启动器与宿主不同进程、或者 Windows 11 记事本一个进程挂多个
    标签页，也能把 probe 打开的东西收干净。
    """
    report: dict = {"attempts": 0, "closed": [], "forced": [], "remaining": 0}
    for attempt in range(1, max(1, attempts) + 1):
        matches = windows_matching(config, class_name=class_name, needle=needle)
        if not matches:
            report["attempts"] = attempt - 1
            return report
        report["attempts"] = attempt
        for item in matches:
            pid = item.get("pid")
            title = item.get("title") or ""
            graceful = close_window_gracefully(item)
            record = {"pid": pid, "title": title, "attempt": attempt,
                      "method": "wm_close" if graceful else "taskkill"}
            report["closed"].append(record)
            time.sleep(0.6)
            # 窗口还在就按窗口 pid 强杀；启动器 pid 对 UWP 无效，必须用这个 pid。
            still = windows_matching(config, class_name=class_name, needle=needle)
            if still and pid:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    check=False,
                )
                report["forced"].append({"pid": pid, "title": title})
                time.sleep(0.4)
    report["remaining"] = len(
        windows_matching(config, class_name=class_name, needle=needle)
    )
    return report


def walk(node):
    yield node
    for child in node.get("children") or []:
        yield from walk(child)


def summarise(tree: dict) -> dict:
    nodes = list(walk(tree))
    return {
        "node_count": len(nodes),
        "control_types": sorted({n["control_type"] for n in nodes}),
        "named_controls": [
            {"control_type": n["control_type"], "name": n["name"][:40],
             "automation_id": n["automation_id"]}
            for n in nodes
            if n["name"]
        ][:15],
    }


def plm_diagnosis(
    window: dict, tree: dict | None, *, known_names: set[str] | None = None
) -> dict:
    """控件树异常小的时候，查一下是不是 UWP 应用被 PLM 挂起了。

    UWP 应用（计算器、设置、画图）不活跃时会被系统挂起：进程还在、窗口还在，
    但内容树没挂载，UIA 只能看到标题栏那几个节点，点击必然 CONTROL_NOT_FOUND。
    这种情况报"定位失败"会误导人，所以单独给一条【诊断】。

    优先看窗口自己的进程 —— 它挂着就是直接证据；没有的话再退到"系统里有没有
    别的打包应用挂着"，那只是旁证，``known_names`` 用来把旁证收敛到相关进程。
    """
    nodes = count_nodes(tree)
    if nodes >= MIN_EXPECTED_NODES:
        return {"plm_suspected": False, "node_count": nodes}
    pid = window.get("pid")
    suspended = suspended_processes(packaged_only=True)
    own = [item for item in suspended if pid and item["pid"] == pid]
    if own:
        suspended = own
    elif known_names:
        wanted = {name.lower() for name in known_names}
        narrowed = [item for item in suspended if item["name"].lower() in wanted]
        if narrowed:
            suspended = narrowed
    hint = plm_hint(nodes, suspended, window_title=window.get("title", ""))
    report = {"plm_suspected": hint is not None, "node_count": nodes, "suspended": suspended}
    if hint:
        report["hint"] = f"【诊断】{hint}"
    return report


def emit_diagnosis(report: dict) -> None:
    hint = report.get("hint")
    if hint:
        print(f"  {hint}")
        sys.stdout.flush()


# --------------------------------------------------------------------------
# 1. 记事本 —— WinUI3，标准 UIA（TextBox / Document + ValuePattern）
# --------------------------------------------------------------------------


def probe_notepad(config) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="appport-notepad-"))
    doc = workdir / "appport-demo.txt"
    doc.write_text("", encoding="utf-8")
    process = subprocess.Popen(["notepad.exe", str(doc)])
    steps: list[dict] = []
    try:
        window = wait_window(config, doc.name)
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {"target": "notepad", "result": "失败", "reason": "窗口未出现", "steps": steps}
        title = window["title"]

        inspected = run_tool("inspect_window", {"window": title, "max_depth": 3}, config=config)
        steps.append({
            "step": "inspect_window(max_depth=3)",
            "ok": inspected["ok"],
            "summary": summarise(inspected["data"]["window"]) if inspected["ok"] else None,
        })

        text = "记事本真机测试 pass"
        written = run_tool(
            "set_text", {"window": title, "text": text, "mode": "value"}, config=config
        )
        steps.append({
            "step": "set_text(mode=value)",
            "ok": written["ok"],
            "method": (written.get("data") or {}).get("method"),
            "control": (written.get("data") or {}).get("control"),
            "error": written.get("error"),
        })

        typed = run_tool(
            "set_text", {"window": title, "text": " TYPED", "mode": "type"}, config=config
        )
        steps.append({
            "step": "set_text(mode=type)",
            "ok": typed["ok"],
            "method": (typed.get("data") or {}).get("method"),
            "focused": (typed.get("data") or {}).get("focused"),
            "verified": (typed.get("data") or {}).get("verified"),
            "error": typed.get("error"),
        })

        readback = run_tool("read_value", {"window": title}, config=config)
        value = (readback.get("data") or {}).get("value")
        steps.append({
            "step": "read_value",
            "ok": readback["ok"],
            "source": (readback.get("data") or {}).get("source"),
            "value": value,
        })

        clicked = run_tool("click_control", {"window": title, "name": "关闭"}, config=config)
        steps.append({
            "step": "click_control(name=关闭)",
            "ok": clicked["ok"],
            "method": (clicked.get("data") or {}).get("method"),
        })

        passed = (
            written["ok"]
            and isinstance(value, str)
            and text in value
            and "TYPED" in value
        )
        return {"target": "notepad", "result": "通过" if passed else "部分通过", "steps": steps}
    finally:
        # Win11 记事本一个进程挂多个标签页，先按窗口收尾再杀启动器。
        # 用文档名收窄，别把用户自己开着的记事本一起关掉。
        cleanup = close_windows(config, class_name="Notepad", needle=doc.stem)
        kill(process)
        steps.append({"step": "cleanup", "report": cleanup})
        doc.unlink(missing_ok=True)
        try:
            workdir.rmdir()
        except OSError:
            pass


# --------------------------------------------------------------------------
# 2. 计算器 —— WinUI3 + XAML，按钮深藏在容器里
# --------------------------------------------------------------------------


def probe_calc(config) -> dict:
    process = subprocess.Popen(["calc.exe"])
    steps: list[dict] = []
    try:
        window = wait_window(config, "计算器")
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {"target": "calc", "result": "失败", "reason": "窗口未出现", "steps": steps}
        title = window["title"]

        inspected = run_tool("inspect_window", {"window": title, "max_depth": 6}, config=config)
        buttons = []
        if inspected["ok"]:
            buttons = [
                {"name": n["name"], "automation_id": n["automation_id"]}
                for n in walk(inspected["data"]["window"])
                if n["control_type"] == "Button"
            ]
        steps.append({
            "step": "inspect_window(max_depth=6)",
            "ok": inspected["ok"],
            "button_count": len(buttons),
            "buttons": buttons[:14],
        })
        diagnosis = plm_diagnosis(
            window,
            inspected["data"]["window"] if inspected["ok"] else None,
            # UWP 窗口的 pid 是 ApplicationFrameHost，真正的内容进程按镜像名找。
            known_names={"CalculatorApp.exe"},
        )
        steps.append({"step": "plm_diagnosis", **diagnosis})
        emit_diagnosis(diagnosis)

        # 等计算器真正就绪：信息控件能读出来才算 UI 树已挂上。
        for _ in range(40):
            probe_read = run_tool(
                "read_value", {"window": title, "automation_id": "CalculatorResults"},
                config=config,
            )
            if probe_read["ok"]:
                break
            time.sleep(0.25)
        steps.append({
            "step": "read_value(automation_id=CalculatorResults) 就绪探测",
            "ok": probe_read["ok"],
            "value": (probe_read.get("data") or {}).get("value"),
        })

        # 计算器的按钮在 6 层容器之下，inspect 只看前几层是看不到的，
        # 但解析定位用的是 locate.search_depth（默认 8），所以能点到。
        clicks: list[dict] = []
        value = None
        for attempt in range(3):
            clicks = []
            for aid in ("num1Button", "plusButton", "num2Button", "equalButton"):
                result = run_tool(
                    "click_control", {"window": title, "automation_id": aid}, config=config
                )
                clicks.append({
                    "automation_id": aid,
                    "ok": result["ok"],
                    "method": (result.get("data") or {}).get("method"),
                    "error": result.get("error"),
                })
                time.sleep(0.7)
            readback = run_tool(
                "read_value", {"window": title, "automation_id": "CalculatorResults"},
                config=config,
            )
            value = (readback.get("data") or {}).get("value")
            if isinstance(value, str) and "3" in value:
                break
            # 上一轮没算对就清空重来。
            run_tool("click_control", {"window": title, "automation_id": "clearButton"},
                     config=config)
            time.sleep(0.7)
        steps.append({"step": "click_control(1 + 2 =)", "clicks": clicks, "attempts": attempt + 1})
        steps.append({
            "step": "read_value(automation_id=CalculatorResults)",
            "ok": readback["ok"],
            "source": (readback.get("data") or {}).get("source"),
            "value": value,
        })

        passed = all(c["ok"] for c in clicks) and isinstance(value, str) and "3" in value
        return {"target": "calc", "result": "通过" if passed else "部分通过", "steps": steps}
    finally:
        # calc.exe 只是 UWP 启动器；按 list_windows 报出的窗口 pid 收尾，
        # 再对 CalculatorApp.exe 兜底，避免留下孤儿进程与未关闭窗口。
        cleanup = close_windows(config, class_name="ApplicationFrameWindow", needle="计算器")
        kill(process)
        kill_image("CalculatorApp.exe")
        steps.append({"step": "cleanup", "report": cleanup})
        steps.append({"step": "cleanup-image", "image": "CalculatorApp.exe"})


# --------------------------------------------------------------------------
# 3. 画图 —— XAML 工具栏 + 自绘画布（关键短板样本）
# --------------------------------------------------------------------------


def probe_mspaint(config) -> dict:
    process = subprocess.Popen(["mspaint.exe"])
    steps: list[dict] = []
    try:
        window = wait_window(config, "画图")
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {"target": "mspaint", "result": "失败", "reason": "窗口未出现", "steps": steps}
        title = window["title"]

        inspected = run_tool("inspect_window", {"window": title, "max_depth": 6}, config=config)
        summary = summarise(inspected["data"]["window"]) if inspected["ok"] else {}
        steps.append({"step": "inspect_window(max_depth=6)", "ok": inspected["ok"], "summary": summary})

        pencil = run_tool(
            "click_control", {"window": title, "name": "铅笔"}, config=config
        )
        steps.append({
            "step": "click_control(name=铅笔)",
            "ok": pencil["ok"],
            "method": (pencil.get("data") or {}).get("method"),
            "control": (pencil.get("data") or {}).get("control"),
            "error": pencil.get("error"),
        })

        # 画布的 UIA Name 会随选中工具变化（“在画布上使用 铅笔 工具”），必须重新 inspect。
        time.sleep(0.6)
        again = run_tool("inspect_window", {"window": title, "max_depth": 8}, config=config)
        canvas = None
        if again["ok"]:
            for node in walk(again["data"]["window"]):
                if "在画布上使用" in (node["name"] or ""):
                    canvas = node
                    break
        steps.append({
            "step": "inspect_window 找画布节点",
            "ok": canvas is not None,
            "canvas": None if canvas is None else {
                "control_type": canvas["control_type"],
                "name": canvas["name"],
                "class_name": canvas["class_name"],
                "rect": canvas["rect"],
            },
        })

        if canvas is not None:
            stroke = run_tool(
                "click_control",
                {"window": title, "name": canvas["name"], "control_type": "Group"},
                config=config,
            )
            steps.append({
                "step": "click_control(画布 Group)",
                "ok": stroke["ok"],
                "method": (stroke.get("data") or {}).get("method"),
                "clicked_at": (stroke.get("data") or {}).get("clicked_at"),
                "error": stroke.get("error"),
            })

        # 画布是自绘的：没有 ValuePattern，只能看标题是否出现修改标记。
        retitled = windows_matching(config, needle="画图")
        new_title = retitled[0]["title"] if retitled else title
        steps.append({
            "step": "list_windows 检查修改标记",
            "title": new_title,
            "modified_marker": new_title.startswith("*"),
        })

        readback = run_tool("read_value", {"window": new_title, "snapshot": True}, config=config)
        steps.append({
            "step": "read_value(snapshot=True)",
            "ok": readback["ok"],
            "source": (readback.get("data") or {}).get("source"),
            "value": (readback.get("data") or {}).get("value"),
        })

        return {
            "target": "mspaint",
            "result": "部分通过",
            "reason": "画布为自绘控件，无 ValuePattern，点击后无法确认像素是否真的落笔；"
                      "窗口快照只能取到缩放比例等零散文本",
            "steps": steps,
        }
    finally:
        # mspaint.exe 同样是 UWP 启动器，按窗口 pid 收尾再兜底镜像名。
        cleanup = close_windows(config, needle="画图")
        kill(process)
        kill_image("mspaint.exe")
        steps.append({"step": "cleanup", "report": cleanup})


# --------------------------------------------------------------------------
# 4. 文件资源管理器 —— 经典 Win32 + 现代 DUI 混合
# --------------------------------------------------------------------------


def probe_explorer(config) -> dict:
    # 必须在 C:\Users\Public 下建目录：tempfile.mkdtemp() 会写显式 DACL，
    # 缺 INTERACTIVE 权限时 explorer 会弹“无权访问该文件夹”对话框。
    workdir = PUBLIC_DIR / f"appport-explorer-{os.getpid()}-{time.time_ns()}"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "a.txt").write_text("appport bridge explorer probe\n", encoding="utf-8")

    # 普通 "explorer.exe <path>" 会复用已有进程，标题停在“文件资源管理器”；
    # /n, 强制开新窗口，标题才带目录名。
    process = subprocess.Popen(["explorer.exe", f"/n,{workdir}"])
    steps: list[dict] = []
    title = ""
    try:
        window = wait_window(config, workdir.name, class_name="CabinetWClass")
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {
                "target": "explorer",
                "result": "失败",
                "reason": "窗口未出现（可能弹出了权限对话框）",
                "steps": steps,
            }
        title = window["title"]

        inspected = run_tool("inspect_window", {"window": title, "max_depth": 5}, config=config)
        summary = summarise(inspected["data"]["window"]) if inspected["ok"] else {}
        nodes = list(walk(inspected["data"]["window"])) if inspected["ok"] else []
        summary.update({
            "has_address_bar": any(n["name"] == "地址栏" for n in nodes),
            "has_file_list": any(n["control_type"] == "ListItem" for n in nodes),
        })
        steps.append({"step": "inspect_window(max_depth=5)", "ok": inspected["ok"], "summary": summary})

        item = run_tool(
            "click_control",
            {"window": title, "name": "a.txt", "control_type": "ListItem"},
            config=config,
        )
        steps.append({
            "step": "click_control(name=a.txt)",
            "ok": item["ok"],
            "method": (item.get("data") or {}).get("method"),
            "located_by": (item.get("data") or {}).get("located_by"),
            "error": item.get("error"),
        })

        address = run_tool("read_value", {"window": title, "name": "地址栏"}, config=config)
        steps.append({
            "step": "read_value(name=地址栏)",
            "ok": address["ok"],
            "source": (address.get("data") or {}).get("source"),
            "value": (address.get("data") or {}).get("value"),
        })

        target_path = str(workdir)
        written = run_tool(
            "set_text",
            {"window": title, "name": "地址栏", "text": target_path, "mode": "value"},
            config=config,
        )
        time.sleep(0.4)
        readback = run_tool("read_value", {"window": title, "name": "地址栏"}, config=config)
        value = (readback.get("data") or {}).get("value")
        steps.append({
            "step": "set_text(name=地址栏) + 回读",
            "ok": written["ok"],
            "method": (written.get("data") or {}).get("method"),
            "value": value,
            "verified": value == target_path,
            "error": written.get("error"),
        })

        passed = item["ok"] and written["ok"] and value == target_path
        return {"target": "explorer", "result": "通过" if passed else "部分通过", "steps": steps}
    finally:
        if title:
            run_tool("click_control", {"window": title, "name": "关闭"}, config=config)
        cleanup = close_windows(config, needle=workdir.name, class_name="CabinetWClass")
        kill(process)
        steps.append({"step": "cleanup", "report": cleanup})
        time.sleep(0.5)
        try:
            (workdir / "a.txt").unlink(missing_ok=True)
            workdir.rmdir()
        except OSError:
            pass


# --------------------------------------------------------------------------
# 5. Windows Terminal —— 完全自绘，只有 TextPattern
# --------------------------------------------------------------------------


def probe_wt(config) -> dict:
    process = subprocess.Popen(["wt.exe", "-w", "0", "powershell", "-NoLogo"])
    steps: list[dict] = []
    try:
        window = wait_window(config, "", class_name="CASCADIA_HOSTING_WINDOW_CLASS")
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {
                "target": "wt",
                "result": "失败",
                "reason": "窗口未出现（Windows Terminal 可能未安装）",
                "steps": steps,
            }
        title = window["title"]
        pid = window["pid"]

        inspected = run_tool(
            "inspect_window", {"window": title, "pid": pid, "max_depth": 8}, config=config
        )
        summary = {}
        if inspected["ok"]:
            nodes = list(walk(inspected["data"]["window"]))
            summary = {
                "node_count": len(nodes),
                "control_types": sorted({n["control_type"] for n in nodes}),
                "terminal_surface": [
                    {"control_type": n["control_type"], "name": n["name"][:30],
                     "class_name": n["class_name"]}
                    for n in nodes
                    if n["class_name"] == "TermControl"
                ],
            }
        steps.append({"step": "inspect_window(max_depth=8)", "ok": inspected["ok"], "summary": summary})

        marker = f"APPPORT_{os.getpid()}"
        typed = run_tool(
            "set_text",
            {"window": title, "pid": pid, "name": "powershell",
             "text": f"echo {marker}\r", "mode": "type"},
            config=config,
        )
        steps.append({
            "step": f"set_text(mode=type, echo {marker})",
            "ok": typed["ok"],
            "method": (typed.get("data") or {}).get("method"),
            "focused": (typed.get("data") or {}).get("focused"),
            "error": typed.get("error"),
        })

        time.sleep(2.0)
        after = run_tool(
            "read_value", {"window": title, "pid": pid, "name": "powershell"}, config=config
        )
        value = (after.get("data") or {}).get("value") or ""
        steps.append({
            "step": "read_value(name=powershell)",
            "ok": after["ok"],
            "source": (after.get("data") or {}).get("source"),
            "value_tail": value[-160:],
            "verified": marker in value,
        })
        passed = typed["ok"] and marker in value
        return {
            "target": "wt",
            "result": "通过" if passed else "部分通过",
            "reason": None if passed else "命令已键入但输出未在 TextPattern 中出现",
            "steps": steps,
        }
    finally:
        cleanup = close_windows(config, class_name="CASCADIA_HOSTING_WINDOW_CLASS")
        kill(process)
        steps.append({"step": "cleanup", "report": cleanup})


# --------------------------------------------------------------------------
# 6. Everything —— 第三方 Win32 原生控件（SysListView32）
# --------------------------------------------------------------------------


def probe_everything(config) -> dict:
    if not os.path.exists(EVERYTHING_EXE):
        return {
            "target": "everything",
            "result": "失败",
            "reason": f"未安装 Everything（{EVERYTHING_EXE} 不存在）",
            "steps": [],
        }

    already_running = windows_matching(config, class_name="EVERYTHING")
    process = None if already_running else subprocess.Popen([EVERYTHING_EXE])
    steps: list[dict] = []
    try:
        window = wait_window(config, "", class_name="EVERYTHING", tries=40)
        steps.append({"step": "list_windows", "ok": bool(window), "window": window})
        if not window:
            return {"target": "everything", "result": "失败", "reason": "窗口未出现", "steps": steps}
        title = window["title"]
        pid = window["pid"]

        inspected = run_tool(
            "inspect_window", {"window": title, "pid": pid, "max_depth": 6}, config=config
        )
        summary = {}
        if inspected["ok"]:
            nodes = list(walk(inspected["data"]["window"]))
            summary = {
                "node_count": len(nodes),
                "control_types": sorted({n["control_type"] for n in nodes}),
                "search_box": [
                    {"control_type": n["control_type"], "automation_id": n["automation_id"],
                     "class_name": n["class_name"]}
                    for n in nodes
                    if n["automation_id"] == "10007"
                ],
                "list_view": [
                    {"control_type": n["control_type"], "automation_id": n["automation_id"],
                     "class_name": n["class_name"]}
                    for n in nodes
                    if n["automation_id"] == "10020"
                ],
            }
        steps.append({"step": "inspect_window(max_depth=6)", "ok": inspected["ok"], "summary": summary})

        keyword = "appport_bridge"
        written = run_tool(
            "set_text",
            {"window": title, "pid": pid, "automation_id": "10007",
             "text": keyword, "mode": "value"},
            config=config,
        )
        steps.append({
            "step": f"set_text(automation_id=10007, text={keyword})",
            "ok": written["ok"],
            "method": (written.get("data") or {}).get("method"),
            "control": (written.get("data") or {}).get("control"),
            "error": written.get("error"),
        })

        # Everything 把搜索词写进标题栏，可当作“搜索已生效”的信号。
        time.sleep(1.5)
        retitled = windows_matching(config, class_name="EVERYTHING")
        new_title = retitled[0]["title"] if retitled else ""
        steps.append({
            "step": "list_windows 标题变化校验",
            "ok": keyword in new_title,
            "title": new_title,
        })

        # SysListView32 没有 ValuePattern，靠子项文本回读。
        # 首次启动要建索引（状态栏“更新数据库…/正在扫描”），轮询等它就绪。
        deadline = time.time() + 240
        list_value = status_value = ""
        while time.time() < deadline:
            listing = run_tool(
                "read_value",
                {"window": new_title or title, "pid": pid, "automation_id": "10020"},
                config=config,
            )
            status = run_tool(
                "read_value",
                {"window": new_title or title, "pid": pid, "automation_id": "10010"},
                config=config,
            )
            list_value = (listing.get("data") or {}).get("value") or ""
            status_value = (status.get("data") or {}).get("value") or ""
            if keyword in list_value:
                break
            if "更新数据库" not in status_value and "扫描" not in status_value:
                time.sleep(2.0)
                continue
            time.sleep(2.0)

        steps.append({
            "step": "read_value(automation_id=10020 结果列表)",
            "ok": bool(list_value),
            "source": "control",
            "value": list_value[-300:],
        })
        steps.append({
            "step": "read_value(automation_id=10010 状态栏)",
            "ok": bool(status_value),
            "value": status_value,
        })

        reasons = []
        if not written["ok"]:
            reasons.append("搜索框写入失败")
        if keyword not in new_title:
            reasons.append("标题未随搜索变化")
        if keyword not in list_value:
            reasons.append("结果列表读不到命中项（索引未就绪）")
        return {
            "target": "everything",
            "result": "通过" if not reasons else "部分通过",
            "reason": None if not reasons else "；".join(reasons),
            "steps": steps,
        }
    finally:
        # 只关我们启动的实例；用户自己开着的 Everything 不动。
        if process is not None:
            cleanup = close_windows(config, class_name="EVERYTHING")
            kill(process)
            steps.append({"step": "cleanup", "report": cleanup})


PROBES = {
    "notepad": probe_notepad,
    "calc": probe_calc,
    "mspaint": probe_mspaint,
    "explorer": probe_explorer,
    "wt": probe_wt,
    "everything": probe_everything,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=sorted(PROBES) + ["all"])
    args = parser.parse_args(argv)

    config, warnings = load_config()
    for warning in warnings:
        print(f"[warn] {warning}", file=sys.stderr)

    targets = sorted(PROBES) if args.target == "all" else [args.target]
    results = []
    for target in targets:
        print(f"=== {target} ===")
        try:
            results.append(PROBES[target](config))
        except Exception as exc:  # noqa: BLE001 - 验收脚本，失败要记录不要中断
            results.append({
                "target": target,
                "result": "失败",
                "reason": f"{type(exc).__name__}: {exc}",
                "steps": [],
            })
        time.sleep(0.5)

    print("=== SUMMARY ===")
    print(json.dumps(
        [{"target": r["target"], "result": r["result"], "reason": r.get("reason")} for r in results],
        ensure_ascii=False,
    ))
    out = Path(__file__).resolve().parents[1] / "docs" / "compat-results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"完整步骤已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
