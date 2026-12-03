"""CLI exit tests: subcommands are generated from the ToolDefinitions."""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from appport_bridge import cli
from appport_bridge.tools import TOOL_DEFINITIONS

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

#: Deterministic help width. Rich renders no option table at all when the
#: terminal is very narrow (``COLUMNS=40`` drops ``--window`` entirely), so pin it.
HELP_ENV = {"COLUMNS": "120"}


def plain(text: str) -> str:
    """Strip ANSI escapes from CLI output.

    Typer turns rich's terminal mode on whenever ``GITHUB_ACTIONS``,
    ``FORCE_COLOR`` or ``PY_COLORS`` is set (see ``typer/rich_utils.py``'s
    ``FORCE_TERMINAL``), which is true on every GitHub Actions runner. Rich then
    styles the option name in pieces -- ``ESC[1m-ESC[0m`` + ``ESC[1m-window ESC[0m``
    -- so the literal string ``--window`` never appears in the raw output.
    """
    return _ANSI.sub("", text)


def invoke_help(app, argv):
    """Invoke ``argv`` with a pinned width and return the result."""
    return CliRunner().invoke(app, argv, env=dict(HELP_ENV))


@pytest.fixture()
def app():
    return cli.build_typer_app()


@pytest.fixture()
def runner():
    return CliRunner()


def _to_kebab(name: str) -> str:
    return name.replace("_", "-")


def test_all_tools_exposed_as_subcommands(app):
    registered = {cmd.name for cmd in app.registered_commands}
    expected = {_to_kebab(d["name"]) for d in TOOL_DEFINITIONS}
    assert expected <= registered


def test_root_help_lists_commands(app):
    result = invoke_help(app, ["--help"])
    assert result.exit_code == 0
    text = plain(result.output)
    for definition in TOOL_DEFINITIONS:
        assert _to_kebab(definition["name"]) in text


def test_subcommand_options_mirror_definitions(app):
    """每个参数都应渲染成 --kebab-case 选项。"""
    for definition in TOOL_DEFINITIONS:
        result = invoke_help(app, [_to_kebab(definition["name"]), "--help"])
        assert result.exit_code == 0
        text = plain(result.output)
        for param in definition["params"]:
            assert f"--{param['name'].replace('_', '-')}" in text


def test_help_survives_forced_color(app, monkeypatch):
    """回归：CI 上 ``GITHUB_ACTIONS=true`` 会让 typer 强制开 rich 终端模式。

    ``typer.rich_utils.FORCE_TERMINAL`` 在**导入时**就由 ``GITHUB_ACTIONS`` /
    ``FORCE_COLOR`` / ``PY_COLORS`` 决定，所以这里直接把它掰成 True 来复现，
    而不是指望 invoke 的 env 能改一个已经算好的模块常量。Rich 把选项名拆成
    多段转义序列（``ESC[1m-ESC[0m`` + ``ESC[1m-window``），裸字符串断言在
    GitHub Actions 的每个 job 上都会挂。
    """
    import typer.rich_utils as rich_utils

    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", True)
    result = CliRunner().invoke(
        app, ["inspect-window", "--help"], env={**HELP_ENV, "GITHUB_ACTIONS": "true"}
    )
    assert result.exit_code == 0
    # 先确认这条路径真的产生了样式，否则测不到东西、下面那条断言会假绿。
    assert "\x1b[" in result.output
    assert "--window" not in result.output
    assert "--window" in plain(result.output)


def test_plain_strips_styled_flag_names():
    assert plain("\x1b[1m-\x1b[0m\x1b[1m-window\x1b[0m") == "--window"


def test_success_outputs_unified_json(app, runner, monkeypatch):
    monkeypatch.setattr(
        cli, "run_tool", lambda name, args, config=None: {"ok": True, "data": {"echo": name}}
    )
    result = runner.invoke(app, ["list-windows"])
    assert result.exit_code == 0
    assert json.loads(result.output) == {"ok": True, "data": {"echo": "list_windows"}}


def test_failure_outputs_envelope_and_exit_code_1(app, runner, monkeypatch):
    monkeypatch.setattr(
        cli,
        "run_tool",
        lambda name, args, config=None: {
            "ok": False,
            "error": {"code": "WINDOW_NOT_FOUND", "message": "没找到"},
        },
    )
    result = runner.invoke(app, ["list-windows"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "WINDOW_NOT_FOUND"


def test_required_option_is_enforced_by_typer(app, runner):
    result = runner.invoke(app, ["click-control"])
    assert result.exit_code != 0


def test_options_are_forwarded_and_none_dropped(app, runner, monkeypatch):
    captured = {}

    def fake_run_tool(name, args, config=None):
        captured["name"] = name
        captured["args"] = args
        return {"ok": True, "data": {}}

    monkeypatch.setattr(cli, "run_tool", fake_run_tool)
    result = runner.invoke(
        app,
        ["click-control", "--window", "记事本", "--name", "保存", "--index", "2"],
    )
    assert result.exit_code == 0
    assert captured["name"] == "click_control"
    # 未显式给出的选项保留其默认值（coordinates=False），None 不会出现
    assert captured["args"]["window"] == "记事本"
    assert captured["args"]["name"] == "保存"
    assert captured["args"]["index"] == 2
    assert captured["args"]["coordinates"] is False
    assert all(value is not None for value in captured["args"].values())


def test_config_error_is_reported_as_json(app, runner, monkeypatch):
    from appport_bridge.config import ConfigError

    def boom(path=None):
        raise ConfigError("配置文件坏了")

    monkeypatch.setattr(cli, "load_config", boom)
    cli._STATE["config"] = None
    result = runner.invoke(app, ["list-windows"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "CONFIG_ERROR"


def test_main_returns_zero_on_success(monkeypatch):
    monkeypatch.setattr(
        cli, "run_tool", lambda name, args, config=None: {"ok": True, "data": {}}
    )
    assert cli.main(["list-windows"]) == 0


def test_version_option_prints_package_version(app, runner):

    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "appport-bridge" in result.output
    assert result.output.strip().split()[-1]


def test_package_version_falls_back_to_source_tree(monkeypatch):
    from importlib import metadata

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(cli.metadata, "version", missing)
    assert cli.package_version() == __import__(
        "appport_bridge"
    ).__version__


def test_version_flag_short_form(app, runner):
    result = runner.invoke(app, ["-V"])
    assert result.exit_code == 0
    assert result.output.startswith("appport-bridge ")


# ------------------------------------------------------------------ diagnose


class _FakeDiagnoseClient:
    """Stand-in for UiaClient: only the three calls diagnose makes."""

    def __init__(self, config=None) -> None:
        self.config = config
        self.window_tree = {"control_type": "Window", "name": "计算器", "children": [{}]}
        self.windows = [{"title": "计算器", "pid": 4242, "class_name": "ApplicationFrameWindow"}]
        self.inspect_calls: list[dict] = []

    def list_windows(self):
        return list(self.windows)

    def inspect_window(self, window, *, pid=None, max_depth=None, include_disabled=None):
        self.inspect_calls.append({"window": window, "pid": pid, "max_depth": max_depth})
        return {
            "window": self.window_tree,
            "backend": "pywinauto",
            "max_depth": max_depth,
            "include_disabled": False,
        }


def _install_diagnose_client(monkeypatch, client):
    monkeypatch.setattr(cli, "UiaClient", lambda config: client)
    cli._STATE["config"] = client.config
    return client


def test_diagnose_reports_healthy_window(app, runner, monkeypatch):
    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli,
        "plm_diagnosis",
        lambda window, tree, **_kw: {"plm_suspected": False, "node_count": 51, "suspended": []},
    )
    result = runner.invoke(app, ["diagnose", "--window", "计算器", "--max-depth", "3"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["window"] == "计算器"
    assert data["pid"] == 4242  # 没给 --pid 时按标题补上
    assert data["node_count"] == 51
    assert data["plm_suspected"] is False
    assert client.inspect_calls == [{"window": "计算器", "pid": None, "max_depth": 3}]


def test_diagnose_surfaces_plm_hint(app, runner, monkeypatch):
    _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli,
        "plm_diagnosis",
        lambda window, tree, **_kw: {
            "plm_suspected": True,
            "node_count": 8,
            "suspended": [{"pid": 99, "name": "CalculatorApp.exe"}],
            "hint": "【诊断】应用被挂起了",
        },
    )
    result = runner.invoke(app, ["diagnose", "--window", "计算器"])
    assert result.exit_code == 0
    data = json.loads(result.output)["data"]
    assert data["plm_suspected"] is True
    assert data["node_count"] == 8
    assert data["hint"].startswith("【诊断】")
    assert data["suspended"][0]["name"] == "CalculatorApp.exe"


def test_diagnose_uses_foreground_window_when_title_omitted(app, runner, monkeypatch):
    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli, "foreground_window", lambda: {"pid": 4242, "title": "计算器"}
    )
    monkeypatch.setattr(
        cli,
        "plm_diagnosis",
        lambda window, tree, **_kw: {"plm_suspected": False, "node_count": 30, "suspended": []},
    )
    result = runner.invoke(app, ["diagnose"])
    assert result.exit_code == 0
    data = json.loads(result.output)["data"]
    assert data["window"] == "计算器"
    assert client.inspect_calls[0]["pid"] == 4242


def test_diagnose_without_window_or_foreground_fails(app, runner, monkeypatch):
    _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(cli, "foreground_window", lambda: None)
    result = runner.invoke(app, ["diagnose"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "WINDOW_NOT_FOUND"


def test_diagnose_reports_window_not_found(app, runner, monkeypatch):
    from appport_bridge.uia import WindowNotFoundError

    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())

    def boom(*_args, **_kwargs):
        raise WindowNotFoundError("未找到标题包含 '计算器' 的窗口")

    monkeypatch.setattr(client, "inspect_window", boom)
    result = runner.invoke(app, ["diagnose", "--window", "计算器"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "WINDOW_NOT_FOUND"


# ------------------------------------------- --pid 作为窗口约束（diagnose 侧）


def test_diagnose_pid_only_picks_window_of_that_pid(app, runner, monkeypatch):
    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli,
        "plm_diagnosis",
        lambda window, tree, **_kw: {
            "plm_suspected": False,
            "node_count": 30,
            "suspended": [],
        },
    )
    result = runner.invoke(app, ["diagnose", "--pid", "4242"])
    assert result.exit_code == 0
    data = json.loads(result.output)["data"]
    assert data["window"] == "计算器"
    assert data["pid"] == 4242
    assert client.inspect_calls == [{"window": "计算器", "pid": 4242, "max_depth": 6}]


def test_diagnose_pid_only_unknown_pid_does_not_use_foreground(app, runner, monkeypatch):
    """关键回归：以前 --pid 在无 --window 分支被完全忽略，退回前台窗口。"""
    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli, "foreground_window", lambda: {"pid": 4242, "title": "计算器"}
    )
    result = runner.invoke(app, ["diagnose", "--pid", "999999"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "WINDOW_NOT_FOUND"
    assert "pid=999999" in payload["error"]["message"]
    assert client.inspect_calls == []


def test_diagnose_pid_only_multiple_windows_requires_window(app, runner, monkeypatch):
    client = _FakeDiagnoseClient()
    client.windows = [
        {"title": "标签一 - 文件资源管理器", "pid": 777, "class_name": "CabinetWClass"},
        {"title": "标签二 - 文件资源管理器", "pid": 777, "class_name": "CabinetWClass"},
    ]
    _install_diagnose_client(monkeypatch, client)
    result = runner.invoke(app, ["diagnose", "--pid", "777"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "WINDOW_AMBIGUOUS"
    assert "2 个窗口" in payload["error"]["message"]
    assert client.inspect_calls == []


def test_diagnose_window_and_pid_both_required(app, runner, monkeypatch):
    """--window 与 --pid 同时给：两者都须匹配，不匹配就报错而不是退回前台。"""
    client = _install_diagnose_client(monkeypatch, _FakeDiagnoseClient())
    monkeypatch.setattr(
        cli, "foreground_window", lambda: {"pid": 4242, "title": "计算器"}
    )
    from appport_bridge.uia import WindowNotFoundError

    def boom(*_args, **_kwargs):
        raise WindowNotFoundError("pid=111 的子窗口里未找到标题包含 '计算器' 的窗口")

    monkeypatch.setattr(client, "inspect_window", boom)
    result = runner.invoke(app, ["diagnose", "--window", "计算器", "--pid", "111"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "WINDOW_NOT_FOUND"


def test_diagnose_passes_related_pids_for_uwp_host(app, runner, monkeypatch):
    """UWP：宿主窗口 pid 与内容进程 pid 都要参与挂起匹配。"""
    client = _FakeDiagnoseClient()
    client.windows = [
        {"title": "计算器", "pid": 36684, "class_name": "ApplicationFrameWindow"},
        {"title": "计算器", "pid": 8028, "class_name": "Windows.UI.Core.CoreWindow"},
    ]
    _install_diagnose_client(monkeypatch, client)
    seen: dict = {}

    def fake_diagnosis(window, tree, **kwargs):
        seen.update(kwargs)
        seen["window"] = window
        return {"plm_suspected": False, "node_count": 30, "suspended": []}

    monkeypatch.setattr(cli, "plm_diagnosis", fake_diagnosis)
    result = runner.invoke(app, ["diagnose", "--window", "计算器", "--pid", "36684"])
    assert result.exit_code == 0
    assert seen["related_pids"] == [8028]
