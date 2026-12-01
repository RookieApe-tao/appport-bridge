"""Minimal smoke test for appport-bridge."""

from appport_bridge import __version__


def test_version() -> None:
    assert __version__ == "0.0.1"
