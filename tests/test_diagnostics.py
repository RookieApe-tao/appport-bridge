"""PLM 挂起诊断的离线测试。

真实实现依赖 WMI / Win32 API，CI 里不能跑；这里把最外层的四个采集函数
（``_suspended_thread_pids`` / ``_thread_states`` / ``_process_names`` /
``_package_full_name``）换成假数据，专测纯逻辑。
"""

from __future__ import annotations

import pytest

from appport_bridge import diagnostics


def _tree(children: int = 0, *, levels: int = 1) -> dict:
    """造一棵 ``inspect_window`` 形状的树。

    ``levels`` 是还能往下的层数：``levels=1`` 时本节点会挂 ``children`` 个叶子，
    ``levels=0`` 就是叶子本身。
    """
    kids = [_tree(children, levels=levels - 1) for _ in range(children)] if levels >= 1 else []
    return {"control_type": "Window", "name": "根", "children": kids}


# ---------------------------------------------------------------- count_nodes


def test_count_nodes_of_empty_tree_is_zero():
    assert diagnostics.count_nodes(None) == 0
    assert diagnostics.count_nodes({}) == 0


def test_count_nodes_counts_root_and_children():
    assert diagnostics.count_nodes(_tree()) == 1
    assert diagnostics.count_nodes(_tree(3)) == 4
    # 两层各 2 个孩子：1 + 2 + 4
    assert diagnostics.count_nodes(_tree(2, levels=2)) == 7


def test_count_nodes_ignores_empty_children_key():
    tree = {"control_type": "Window", "children": []}
    assert diagnostics.count_nodes(tree) == 1


# ------------------------------------------------------------- is_suspended

WAIT_SUSPENDED = (5, 5)


def test_is_suspended_true_when_all_threads_suspended():
    assert diagnostics.is_suspended([WAIT_SUSPENDED, WAIT_SUSPENDED]) is True


def test_is_suspended_false_when_any_thread_running():
    assert diagnostics.is_suspended([WAIT_SUSPENDED, (2, 0)]) is False


def test_is_suspended_false_for_empty_thread_list():
    assert diagnostics.is_suspended([]) is False


# ---------------------------------------------------------------- plm_hint


def test_plm_hint_is_none_when_tree_looks_healthy():
    suspended = [{"pid": 1, "name": "CalculatorApp.exe"}]
    assert diagnostics.plm_hint(51, suspended, window_title="计算器") is None


def test_plm_hint_is_none_when_nothing_is_suspended():
    assert diagnostics.plm_hint(8, [], window_title="计算器") is None


def test_plm_hint_mentions_node_count_and_process():
    hint = diagnostics.plm_hint(
        8, [{"pid": 4321, "name": "CalculatorApp.exe"}], window_title="计算器"
    )
    assert hint is not None
    assert "8 个节点" in hint
    assert "CalculatorApp.exe" in hint
    assert "4321" in hint
    assert "计算器" in hint
    assert "PLM" in hint


def test_plm_hint_caps_listed_processes_at_three():
    suspended = [{"pid": index, "name": f"App{index}.exe"} for index in range(5)]
    hint = diagnostics.plm_hint(3, suspended)
    assert hint is not None
    assert "App4.exe" not in hint
    assert "App2.exe" in hint


def test_plm_hint_uses_threshold_override():
    suspended = [{"pid": 1, "name": "CalculatorApp.exe"}]
    assert diagnostics.plm_hint(20, suspended, threshold=30) is not None


# ------------------------------------------------------- suspended_processes


@pytest.fixture()
def fake_wmi(monkeypatch):
    """把 WMI/Win32 采集换成可编程的假数据。"""
    state = {
        "suspended": {100: 4, 200: 2, 300: 1},
        "names": {100: "CalculatorApp.exe", 200: "chrome.exe", 300: "SystemSettings.exe"},
        "packages": {100: "Microsoft.WindowsCalculator_11.0_x64__8wekyb3d8bbwe"},
        "threads": {
            100: [WAIT_SUSPENDED] * 4,
            200: [WAIT_SUSPENDED, (2, 0)],  # 有线程在跑，不算挂起
            300: [WAIT_SUSPENDED],
        },
    }
    monkeypatch.setattr(diagnostics, "_suspended_thread_pids", lambda: dict(state["suspended"]))
    monkeypatch.setattr(diagnostics, "_process_names", lambda: dict(state["names"]))
    monkeypatch.setattr(
        diagnostics, "_package_full_name", lambda pid: state["packages"].get(pid)
    )
    monkeypatch.setattr(diagnostics, "_thread_states", lambda pid: list(state["threads"].get(pid, [])))
    return state


def test_suspended_processes_skips_partially_running(fake_wmi):
    result = diagnostics.suspended_processes()
    pids = [item["pid"] for item in result]
    assert 200 not in pids  # chrome 有线程在跑
    assert pids == [100, 300]


def test_suspended_processes_packaged_only_filters_win32(fake_wmi):
    result = diagnostics.suspended_processes(packaged_only=True)
    assert [item["pid"] for item in result] == [100]


def test_suspended_processes_known_names_filter(fake_wmi):
    result = diagnostics.suspended_processes(known_names={"CalculatorApp.exe"})
    assert [item["pid"] for item in result] == [100]

    assert diagnostics.suspended_processes(known_names={"nothing.exe"}) == []


def test_suspended_processes_reports_package_when_known(fake_wmi):
    result = diagnostics.suspended_processes(packaged_only=True)
    assert result[0]["package"].startswith("Microsoft.WindowsCalculator")
    assert result[0]["threads"] == 4


def test_suspended_processes_returns_empty_without_candidates(fake_wmi, monkeypatch):
    monkeypatch.setattr(diagnostics, "_suspended_thread_pids", lambda: {})
    assert diagnostics.suspended_processes() == []


def test_suspended_processes_survives_wmi_failure(monkeypatch):
    """_suspended_thread_pids 内部已兜住异常，这里验证上层拿到空表就返回空。"""
    monkeypatch.setattr(diagnostics, "_suspended_thread_pids", lambda: {})
    assert diagnostics.suspended_processes(packaged_only=True) == []


# ------------------------------------------------------------ plm_diagnosis


def test_plm_diagnosis_healthy_tree_short_circuits(fake_wmi):
    """树够大时直接判健康，连 WMI 都不查。"""
    tree = _tree(20)
    report = diagnostics.plm_diagnosis({"pid": 100, "title": "计算器"}, tree)
    assert report == {"plm_suspected": False, "node_count": 21}


def test_plm_diagnosis_matches_own_pid(fake_wmi):
    """窗口自己的进程挂着是直接证据，优先于其它挂起进程。"""
    report = diagnostics.plm_diagnosis({"pid": 100, "title": "计算器"}, _tree(2))
    assert report["plm_suspected"] is True
    assert report["node_count"] == 3
    assert [item["pid"] for item in report["suspended"]] == [100]
    assert report["hint"].startswith("【诊断】")
    assert "计算器" in report["hint"]


def test_plm_diagnosis_falls_back_to_known_names(fake_wmi):
    """窗口 pid 对不上时，退到 known_names 收敛旁证。"""
    report = diagnostics.plm_diagnosis(
        {"pid": 999, "title": "设置"},
        _tree(1),
        known_names={"CalculatorApp.exe"},
    )
    assert report["plm_suspected"] is True
    assert [item["pid"] for item in report["suspended"]] == [100]


def test_plm_diagnosis_no_suspended_processes(fake_wmi, monkeypatch):
    """树小但一个挂起进程都没有：报不是 PLM 问题，不给 hint。"""
    monkeypatch.setattr(diagnostics, "suspended_processes", lambda **_: [])
    report = diagnostics.plm_diagnosis({"pid": 999, "title": "某窗口"}, _tree(1))
    assert report["plm_suspected"] is False
    assert "hint" not in report
    assert report["suspended"] == []


def test_plm_diagnosis_known_names_miss_keeps_all_suspended(fake_wmi):
    """known_names 没命中时保留全部打包挂起进程作旁证（不静默丢弃）。"""
    report = diagnostics.plm_diagnosis(
        {"pid": 999, "title": "某窗口"}, _tree(1), known_names={"nothing.exe"}
    )
    assert report["plm_suspected"] is True
    assert [item["pid"] for item in report["suspended"]] == [100]


def test_plm_diagnosis_survives_wmi_exception(monkeypatch):
    """诊断失败不能把异常抛给调用方。"""

    def boom(**_: object) -> list:
        raise RuntimeError("WMI 挂了")

    monkeypatch.setattr(diagnostics, "suspended_processes", boom)
    report = diagnostics.plm_diagnosis({"pid": 1, "title": "x"}, _tree(1))
    assert report["plm_suspected"] is False
    assert report["suspended"] == []


# --------------------------------------------------------- related_pids / UWP


def _window(title: str, pid: int, class_name: str = "ApplicationFrameWindow") -> dict:
    return {"title": title, "pid": pid, "class_name": class_name}


def test_related_window_pids_collects_same_title_other_pids():
    windows = [
        _window("设置", 36684),
        _window("设置", 8028, "Windows.UI.Core.CoreWindow"),
        _window("别的窗口", 999),
    ]
    assert diagnostics.related_window_pids(windows, title="设置", pid=36684) == [8028]
    assert diagnostics.related_window_pids(windows, title="设置", pid=None) == [36684, 8028]


def test_related_window_pids_ignores_blank_title_and_duplicates():
    assert diagnostics.related_window_pids([_window("x", 1)], title="  ", pid=1) == []
    windows = [_window("A", 2), _window("A", 2)]
    # 同一个 pid 只收一次；自身 pid 排除
    assert diagnostics.related_window_pids(windows, title="A", pid=1) == [2]


def test_plm_diagnosis_matches_related_pid(fake_wmi):
    """UWP 宿主窗口(999) 不挂起，被挂起的是内容进程(300)：related_pids 要能命中。"""
    fake_wmi["packages"][300] = "Microsoft.Windows.SystemSettings_11.0_x64__8wekyb3d8bbwe"
    report = diagnostics.plm_diagnosis(
        {"pid": 999, "title": "设置"}, _tree(1), related_pids=[300]
    )
    assert report["plm_suspected"] is True
    assert [item["pid"] for item in report["suspended"]] == [300]


def test_plm_diagnosis_related_pid_beats_known_names(fake_wmi):
    fake_wmi["packages"][300] = "Microsoft.Windows.SystemSettings_11.0_x64__8wekyb3d8bbwe"
    report = diagnostics.plm_diagnosis(
        {"pid": 999, "title": "设置"},
        _tree(1),
        known_names={"CalculatorApp.exe"},
        related_pids=[300],
    )
    assert [item["pid"] for item in report["suspended"]] == [300]


def test_plm_diagnosis_tolerates_bogus_related_pids(fake_wmi):
    report = diagnostics.plm_diagnosis(
        {"pid": 100, "title": "计算器"}, _tree(1), related_pids=["x", None, 100]
    )
    assert [item["pid"] for item in report["suspended"]] == [100]
