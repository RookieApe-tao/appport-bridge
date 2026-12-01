"""Minimal smoke test for anybridge-bridge."""

from anybridge_bridge import __version__


def test_version() -> None:
    assert __version__ == "0.0.1"