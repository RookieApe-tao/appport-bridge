"""UWP / PLM 挂起诊断。

Windows 的 UWP 应用（计算器、设置、画图……）在不活跃时会被 PLM 挂起：进程还活着、
窗口也还在，但内容树没有挂载，UIA 只能看到外壳（标题栏按钮 + 一个空 Pane）。
这时候 ``click_control`` 报 ``CONTROL_NOT_FOUND``，看起来像是定位写错了，
实际是应用根本没跑起来。

这个模块只做两件事：

- ``suspended_processes()``：找出"全部线程都停在 Suspended 等待态"的进程；
- ``plm_hint()``：控件树节点数异常少 + 存在挂起进程时，拼一句能照着做的提示。

诊断失败一律返回空结果，绝不影响主流程。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

#: 正常应用的内容树远不止这些节点；根 + 标题栏恰好是 8 个左右。
MIN_EXPECTED_NODES = 12

#: ``Win32_Thread``：ThreadState=5 是 Wait，ThreadWaitReason=5 是 Suspended。
_STATE_WAIT = 5
_REASON_SUSPENDED = 5

_SERVICE: Any = None


def count_nodes(tree: Mapping[str, Any] | None) -> int:
    """数一棵 ``inspect_window`` 树的节点数（含根）。"""
    if not tree:
        return 0
    total = 0
    stack = [tree]
    while stack:
        node = stack.pop()
        total += 1
        stack.extend(node.get("children") or [])
    return total


def _service():  # pragma: no cover - 依赖 WMI
    global _SERVICE
    if _SERVICE is None:
        import win32com.client

        locator = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        _SERVICE = locator.ConnectServer(".", "root\\cimv2")
    return _SERVICE


def _package_full_name(process_id: int) -> str | None:  # pragma: no cover - 依赖 Win32
    """进程是 UWP（打包）应用时返回包全名，否则 ``None``。

    普通 Win32 进程调用会以 ``APPMODEL_ERROR_NO_PACKAGE``(15700) 失败，
    正好用来区分"UWP 应用被挂起"和"某个后台进程闲着"。
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetPackageFullName.restype = wintypes.LONG
        handle = kernel32.OpenProcess(0x1000, False, int(process_id))  # QUERY_LIMITED
        if not handle:
            return None
        try:
            length = wintypes.UINT(0)
            kernel32.GetPackageFullName(handle, ctypes.byref(length), None)
            if not length.value:
                return None
            buffer = ctypes.create_unicode_buffer(length.value)
            if kernel32.GetPackageFullName(handle, ctypes.byref(length), buffer) != 0:
                return None
            return buffer.value or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def _suspended_thread_pids() -> dict[int, int]:
    """一次查出所有 Suspended 线程，按 pid 聚合成 ``{pid: 挂起线程数}``。"""
    try:  # pragma: no cover - 依赖 WMI
        service = _service()
        rows = service.ExecQuery(
            "SELECT ProcessHandle FROM Win32_Thread WHERE ThreadWaitReason = 5"
        )
        counts: dict[int, int] = {}
        for row in rows:
            pid = int(row.ProcessHandle)
            counts[pid] = counts.get(pid, 0) + 1
        return counts
    except Exception:  # noqa: BLE001 - 诊断失败不影响主流程
        return {}


def _thread_states(process_id: int) -> list[tuple[int, int]]:  # pragma: no cover
    try:
        service = _service()
        rows = service.ExecQuery(
            "SELECT ThreadState, ThreadWaitReason FROM Win32_Thread "
            f"WHERE ProcessHandle = {int(process_id)}"
        )
        return [(int(row.ThreadState), int(row.ThreadWaitReason)) for row in rows]
    except Exception:  # noqa: BLE001
        return []


def _process_names() -> dict[int, str]:  # pragma: no cover
    try:
        service = _service()
        rows = service.ExecQuery("SELECT ProcessId, Name FROM Win32_Process")
        return {int(row.ProcessId): str(row.Name) for row in rows}
    except Exception:  # noqa: BLE001
        return {}


def is_suspended(threads: Sequence[tuple[int, int]]) -> bool:
    """线程全都在 Suspended 等待态 → 进程被 PLM 冻住。"""
    if not threads:
        return False
    return all(
        state == _STATE_WAIT and reason == _REASON_SUSPENDED for state, reason in threads
    )


def suspended_processes(
    *, known_names: Iterable[str] | None = None, packaged_only: bool = False
) -> list[dict[str, Any]]:
    """枚举当前完全挂起的进程。

    先一次查出所有挂起线程的 pid（一次 WMI 往返），只对这批 pid 复核"是否整个进程
    都挂着"。``known_names`` 给进程名集合时只保留这些；``packaged_only`` 只留 UWP
    （打包）应用 —— 桌面进程闲着不动很常见，只有打包应用被挂起才意味着内容树没挂载。
    """
    candidates = _suspended_thread_pids()  # pragma: no cover - 依赖 WMI
    if not candidates:
        return []
    wanted = {name.lower() for name in known_names} if known_names else None
    names = _process_names()
    result: list[dict[str, Any]] = []
    for pid in candidates:
        name = names.get(pid, "")
        if wanted is not None and name.lower() not in wanted:
            continue
        package = _package_full_name(pid)
        if packaged_only and not package:
            continue
        threads = _thread_states(pid)
        if is_suspended(threads):
            item: dict[str, Any] = {"pid": pid, "name": name, "threads": len(threads)}
            if package:
                item["package"] = package
            result.append(item)
    return result


def plm_hint(
    node_count: int,
    suspended: Sequence[Mapping[str, Any]],
    *,
    window_title: str = "",
    threshold: int = MIN_EXPECTED_NODES,
) -> str | None:
    """节点数偏少且确实有进程挂着时，返回一句可执行的提示；否则 ``None``。"""
    if node_count >= threshold or not suspended:
        return None
    names = "、".join(f"{item.get('name')}(pid {item.get('pid')})" for item in suspended[:3])
    title = f"「{window_title}」" if window_title else "目标窗口"
    return (
        f"{title}的控件树只有 {node_count} 个节点（通常远不止），"
        f"且检测到处于 PLM 挂起状态的进程：{names}。"
        "这多半是 UWP 应用被系统挂起、内容树没有挂载，不是定位写错。"
        "把窗口手动点到前台、等界面画出来再重试；必要时先关掉重开该应用。"
    )


def related_window_pids(
    windows: Iterable[Mapping[str, Any]], *, title: str, pid: int | None
) -> list[int]:
    """同一窗口在枚举里出现的其它 pid（UWP 的宿主窗口与内容窗口）。

    ``list_windows`` 对 UWP 应用通常会报出两条记录：一条 pid 是
    ``ApplicationFrameHost.exe``（外壳），另一条是真实应用进程（标题相同）。
    诊断「是不是被挂起」时两条都得看——外壳进程永远不会被 PLM 挂起。
    """
    wanted = (title or "").strip().casefold()
    if not wanted:
        return []
    result: list[int] = []
    for item in windows:
        item_title = str(item.get("title") or "").strip().casefold()
        if item_title != wanted:
            continue
        item_pid = item.get("pid")
        if item_pid is None or (pid is not None and int(item_pid) == int(pid)):
            continue
        value = int(item_pid)
        if value not in result:
            result.append(value)
    return result


def plm_diagnosis(
    window: Mapping[str, Any],
    tree: Mapping[str, Any] | None,
    *,
    known_names: Iterable[str] | None = None,
    related_pids: Iterable[int] | None = None,
) -> dict[str, Any]:
    """控件树异常小的时候，查一下是不是 UWP 应用被 PLM 挂起了。

    返回 ``{"plm_suspected": bool, "node_count": int, "suspended": [...]}``，
    命中时再加一个 ``hint`` 字段（带 ``【诊断】`` 前缀，可直接打印）。

    优先看窗口自己的进程 —— 它挂着就是直接证据；没有的话再退到"系统里有没有
    别的打包应用挂着"，那只是旁证，``known_names`` 用来把旁证收敛到相关进程。

    UWP 应用尤其容易对不上：顶层窗口常常挂在 ``ApplicationFrameHost.exe`` 下，
    真正被挂起的是内容进程（如 ``CalculatorApp.exe``）。``related_pids`` 用来传
    "同一个窗口在枚举里出现的其它 pid"（UWP 会同时报宿主窗口与内容窗口），这样
    不必做跨进程的句柄解析也能把真实应用进程纳入匹配。

    诊断本身失败（WMI 不可用、权限不足）时返回 ``plm_suspected=False``，
    绝不把诊断异常抛给调用方。
    """
    nodes = count_nodes(tree)
    if nodes >= MIN_EXPECTED_NODES:
        return {"plm_suspected": False, "node_count": nodes}
    try:
        suspended = suspended_processes(packaged_only=True)
    except Exception:  # noqa: BLE001 - 诊断不能影响主流程
        return {"plm_suspected": False, "node_count": nodes, "suspended": []}
    pid = window.get("pid")
    pids = {int(pid)} if pid else set()
    for extra in related_pids or ():
        try:
            pids.add(int(extra))
        except (TypeError, ValueError):
            continue
    own = [item for item in suspended if item["pid"] in pids]
    if own:
        suspended = own
    elif known_names:
        wanted = {name.lower() for name in known_names}
        narrowed = [item for item in suspended if item["name"].lower() in wanted]
        if narrowed:
            suspended = narrowed
    hint = plm_hint(nodes, suspended, window_title=str(window.get("title") or ""))
    report: dict[str, Any] = {
        "plm_suspected": hint is not None,
        "node_count": nodes,
        "suspended": suspended,
    }
    if hint:
        report["hint"] = f"【诊断】{hint}"
    return report

