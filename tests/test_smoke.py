"""Minimal smoke test for appport-bridge."""

import re
from pathlib import Path

from appport_bridge import __version__
from appport_bridge.mcp_server import SERVER_VERSION

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _pyproject_version() -> str:
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    assert match, "pyproject.toml 里找不到 version"
    return match.group(1)


def test_version_matches_pyproject() -> None:
    """__version__ 与 pyproject 的 version 保持同步，避免发版时漂移。"""
    assert __version__ == _pyproject_version()


def test_mcp_server_version_matches_package() -> None:
    """MCP 握手报的版本不能和包版本分家，否则客户端日志会对不上。"""
    assert SERVER_VERSION == __version__
