"""CLI exit tests: subcommands are generated from the ToolDefinitions."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from appport_bridge import cli
from appport_bridge.tools import TOOL_DEFINITIONS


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


def test_root_help_lists_commands(app, runner):
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for definition in TOOL_DEFINITIONS:
        assert _to_kebab(definition["name"]) in result.output


def test_subcommand_options_mirror_definitions(app, runner):
    """每个参数都应渲染成 --kebab-case 选项。"""
    for definition in TOOL_DEFINITIONS:
        result = runner.invoke(app, [_to_kebab(definition["name"]), "--help"])
        assert result.exit_code == 0
        for param in definition["params"]:
            assert f"--{param['name'].replace('_', '-')}" in result.output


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
    from appport_bridge import __version__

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
