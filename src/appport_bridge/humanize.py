"""Human-like mouse and keyboard simulation.

Every timing and jitter value is drawn from a configurable ``min``-``max``
range so two runs never look identical.  The module is deterministic in tests
through :func:`random.seed` and through the injectable ``sleep`` / ``rand``
callables.

Set ``Humanize(enabled=False)`` to disable the whole layer: clicks then jump
straight to the target and typing happens without per-character delays.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from .config import HumanizeConfig

__all__ = [
    "Humanize",
    "HumanizeError",
    "MouseMover",
    "RecordingMover",
]


class HumanizeError(Exception):
    def __init__(self, message: str, *, code: str = "HUMANIZE_ERROR") -> None:
        super().__init__(message)
        self.code = code


class MouseMover(Protocol):
    """Minimal surface a mouse backend must provide."""

    def move_to(self, x: int, y: int) -> None: ...

    def click(self, x: int, y: int) -> None: ...


class RecordingMover:
    """Test double that records every move/click without touching the desktop."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int, int]] = []

    def move_to(self, x: int, y: int) -> None:
        self.events.append(("move", x, y))

    def click(self, x: int, y: int) -> None:
        self.events.append(("click", x, y))

    def positions(self) -> list[tuple[int, int]]:
        return [(x, y) for _, x, y in self.events]

    def clicks(self) -> list[tuple[int, int]]:
        return [(x, y) for kind, x, y in self.events if kind == "click"]


class _Win32Mover:
    """Default mover backed by pywinauto's win32 mouse helpers."""

    def __init__(self) -> None:
        try:  # pragma: no cover - real backend path
            import pywinauto.mouse as mouse
        except ImportError as exc:  # pragma: no cover
            raise HumanizeError(
                "拟人化鼠标需要 pywinauto，请执行 pip install pywinauto",
                code="BACKEND_MISSING",
            ) from exc
        self._mouse = mouse

    def move_to(self, x: int, y: int) -> None:  # pragma: no cover
        self._mouse.move(coords=(int(x), int(y)))

    def click(self, x: int, y: int) -> None:  # pragma: no cover
        self._mouse.click(button="left", coords=(int(x), int(y)))


def _ease_in_out(t: float) -> float:
    """Smooth-step easing: slow start, fast middle, slow end."""
    return t * t * (3.0 - 2.0 * t)


@dataclass
class Humanize:
    """Apply human-like timing and jitter to pointer/keyboard actions."""

    config: HumanizeConfig = HumanizeConfig()
    sleep: Callable[[float], None] = time.sleep
    rand: Callable[[], random.Random] = random.Random
    mover: MouseMover | None = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def _mover(self) -> MouseMover:
        if self.mover is None:
            self.mover = _Win32Mover()
        return self.mover

    def _rng(self) -> random.Random:
        rng = self.rand()
        if not isinstance(rng, random.Random):
            raise HumanizeError("rand 必须返回 random.Random 实例")
        return rng

    def sleep_pre_click(self) -> None:
        if not self.enabled:
            return
        cfg = self.config
        delay_ms = self._rng().uniform(
            cfg.pre_click_delay_ms_min, cfg.pre_click_delay_ms_max
        )
        if delay_ms > 0:
            self.sleep(delay_ms / 1000.0)

    def sleep_post_click(self) -> None:
        if not self.enabled:
            return
        cfg = self.config
        delay_ms = self._rng().uniform(
            cfg.post_click_delay_ms_min, cfg.post_click_delay_ms_max
        )
        if delay_ms > 0:
            self.sleep(delay_ms / 1000.0)

    def typing_delay(self) -> None:
        """Sleep the per-character typing delay (no-op when disabled)."""
        if not self.enabled:
            return
        cfg = self.config
        delay_ms = self._rng().uniform(
            cfg.typing_delay_ms_min, cfg.typing_delay_ms_max
        )
        if delay_ms > 0:
            self.sleep(delay_ms / 1000.0)

    def jittered_point(self, x: int, y: int) -> tuple[int, int]:
        """Offset ``(x, y)`` by a random amount within ``±click_jitter_px``."""
        if not self.enabled:
            return int(x), int(y)
        radius = self.config.click_jitter_px
        if radius <= 0:
            return int(x), int(y)
        rng = self._rng()
        return (
            int(x) + rng.randint(-radius, radius),
            int(y) + rng.randint(-radius, radius),
        )

    def move_steps(
        self, start: tuple[int, int], end: tuple[int, int], *, steps: int = 12
    ) -> list[tuple[int, int]]:
        """Return eased intermediate waypoints from ``start`` to ``end``."""
        if not self.enabled:
            return [end]
        if steps < 1:
            steps = 1
        x0, y0 = start
        x1, y1 = end
        points: list[tuple[int, int]] = []
        for i in range(1, steps + 1):
            t = _ease_in_out(i / steps)
            points.append((round(x0 + (x1 - x0) * t), round(y0 + (y1 - y0) * t)))
        return points

    def click(
        self,
        x: int,
        y: int,
        *,
        start: tuple[int, int] | None = None,
        mover: MouseMover | None = None,
    ) -> dict[str, object]:
        """Click ``(x, y)`` with jitter, eased travel and surrounding delays."""
        target = mover if mover is not None else self._mover()
        jittered = self.jittered_point(x, y)
        if not self.enabled:
            target.click(*jittered)
            return {
                "humanized": False,
                "requested": [int(x), int(y)],
                "clicked": [jittered[0], jittered[1]],
                "steps": 0,
                "delays_ms": [0.0, 0.0],
            }

        origin = start if start is not None else self._current_position(jittered)
        waypoints = self.move_steps(tuple(origin), jittered)
        for point in waypoints:
            target.move_to(*point)

        pre_ms = self._rng().uniform(
            self.config.pre_click_delay_ms_min, self.config.pre_click_delay_ms_max
        )
        if pre_ms > 0:
            self.sleep(pre_ms / 1000.0)
        target.click(*jittered)
        post_ms = self._rng().uniform(
            self.config.post_click_delay_ms_min, self.config.post_click_delay_ms_max
        )
        if post_ms > 0:
            self.sleep(post_ms / 1000.0)
        return {
            "humanized": True,
            "requested": [int(x), int(y)],
            "clicked": [jittered[0], jittered[1]],
            "steps": len(waypoints),
            "delays_ms": [round(pre_ms, 1), round(post_ms, 1)],
        }

    @staticmethod
    def _current_position(fallback: tuple[int, int]) -> tuple[int, int]:
        try:  # pragma: no cover - depends on a live desktop
            from pywinauto import win32functions

            pos = win32functions.GetCursorPos()
            return int(pos.x), int(pos.y)
        except Exception:  # pragma: no cover
            return fallback

    def type_text(
        self,
        text: str,
        *,
        type_fn: Callable[[str], None],
        pause_fn: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        """Type ``text`` one character at a time with random inter-key delays."""
        if not self.enabled:
            type_fn(text)
            return {"humanized": False, "chars": len(text), "total_delay_ms": 0.0}

        total = 0.0
        for char in text:
            type_fn(char)
            delay_ms = self._rng().uniform(
                self.config.typing_delay_ms_min, self.config.typing_delay_ms_max
            )
            total += delay_ms
            if pause_fn is not None:
                pause_fn()
            else:
                self.sleep(delay_ms / 1000.0)
        return {
            "humanized": True,
            "chars": len(text),
            "total_delay_ms": round(total, 1),
        }
