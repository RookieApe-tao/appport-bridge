"""Configuration loading for appport-bridge.

Settings live in ``config.toml`` at the project root.  Every value is optional:
missing or invalid values fall back to the defaults declared here, so a broken
config file never makes the bridge unusable (only a syntactically invalid TOML
file raises :class:`ConfigError`).

Layout::

    [timeouts]
    com_timeout_ms = 8000
    search_timeout_ms = 3000

    [humanize]
    enabled = true
    click_jitter_px = 3
    pre_click_delay_ms_min = 50
    pre_click_delay_ms_max = 200
    post_click_delay_ms_min = 50
    post_click_delay_ms_max = 150
    typing_delay_ms_min = 30
    typing_delay_ms_max = 120
    focus_settle_ms = 80

    [inspect]
    max_depth = 4
    include_disabled = false

    [locate]
    priority = ["automation_id", "name"]
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

__all__ = [
    "CacheConfig",
    "Config",
    "ConfigError",
    "HumanizeConfig",
    "InspectConfig",
    "LocateConfig",
    "TimeoutsConfig",
    "TreeConfig",
    "DEFAULT_CONFIG_PATH",
    "default_config_path",
    "load_config",
    "parse_config",
]

# Repository root (…/appport-bridge) — src/appport_bridge/config.py -> parents[2].
_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = _PACKAGE_ROOT / "config.toml"

LOCATE_FIELDS = ("automation_id", "name", "class_name", "control_type")


class ConfigError(Exception):
    """Raised when the config file itself cannot be parsed."""

    def __init__(self, message: str, *, code: str = "CONFIG_ERROR") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TimeoutsConfig:
    """Timeout guards for cross-process COM calls."""

    com_timeout_ms: int = 8000
    search_timeout_ms: int = 3000


@dataclass(frozen=True)
class HumanizeConfig:
    """Human-like input simulation."""

    enabled: bool = True
    click_jitter_px: int = 3
    pre_click_delay_ms_min: int = 50
    pre_click_delay_ms_max: int = 200
    post_click_delay_ms_min: int = 50
    post_click_delay_ms_max: int = 150
    typing_delay_ms_min: int = 30
    typing_delay_ms_max: int = 120
    focus_settle_ms: int = 80


@dataclass(frozen=True)
class InspectConfig:
    """Control-tree inspection defaults."""

    max_depth: int = 4
    include_disabled: bool = False


@dataclass(frozen=True)
class TreeConfig:
    """Guards applied while walking a control tree."""

    #: Upper bound on how many children a single node may contribute.
    #: Without it, software that exposes its whole result set as UIA children
    #: (Everything: 9300+ ListItems) blows past ``timeouts.com_timeout_ms``.
    #: ``0`` disables the bound and restores the historical behaviour.
    max_children: int = 100


@dataclass(frozen=True)
class CacheConfig:
    """Locate-result cache (see ``uia._LocateCache``)."""

    #: 命中缓存的定位会跳过整棵控件树的重枚举（实测 ~2s/次）。
    #: 关掉后每次定位都重新走一遍树，行为与 0.3.x 一致。
    enabled: bool = True
    #: 缓存条目的存活时间（毫秒）。0 表示不过期，只靠活体校验兜底。
    ttl_ms: int = 5000
    #: 最多缓存多少条定位结果；超出后按 LRU 淘汰。
    max_entries: int = 256


@dataclass(frozen=True)
class LocateConfig:
    """Order in which control attributes are matched when locating a control."""

    priority: tuple[str, ...] = ("automation_id", "name")
    #: Depth used when walking a window to find a control.  It is intentionally
    #: deeper than ``inspect.max_depth``: inspection is meant to stay readable,
    #: while locating must still reach buttons nested in deep containers (e.g.
    #: the Win11 calculator keeps its keypad below four levels of grouping).
    search_depth: int = 8


@dataclass(frozen=True)
class Config:
    """Fully resolved bridge configuration."""

    timeouts: TimeoutsConfig = field(default_factory=TimeoutsConfig)
    humanize: HumanizeConfig = field(default_factory=HumanizeConfig)
    inspect: InspectConfig = field(default_factory=InspectConfig)
    locate: LocateConfig = field(default_factory=LocateConfig)
    tree: TreeConfig = field(default_factory=TreeConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    source: str | None = None


def default_config_path() -> Path:
    """Return the default ``config.toml`` path (project root)."""
    return DEFAULT_CONFIG_PATH


def _as_int(value: Any, default: int, *, lo: int, hi: int) -> tuple[int, bool]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default, False
    if isinstance(value, float) and not value.is_integer():
        return default, False
    number = int(value)
    if not lo <= number <= hi:
        return default, False
    return number, True


def _as_bool(value: Any, default: bool) -> tuple[bool, bool]:
    if isinstance(value, bool):
        return value, True
    return default, False


def _as_range(
    table: dict[str, Any],
    lo_key: str,
    hi_key: str,
    default: tuple[int, int],
    *,
    hi: int,
    warnings: list[str],
    label: str,
) -> tuple[int, int]:
    lo, ok_lo = _as_int(table.get(lo_key, default[0]), default[0], lo=0, hi=hi)
    hi_v, ok_hi = _as_int(table.get(hi_key, default[1]), default[1], lo=0, hi=hi)
    if not ok_lo:
        warnings.append(f"{label}.{lo_key} 非法，使用默认值 {default[0]}")
    if not ok_hi:
        warnings.append(f"{label}.{hi_key} 非法，使用默认值 {default[1]}")
    if lo > hi_v:
        warnings.append(f"{label} 区间 {lo}>{hi_v} 非法，使用默认值 {default}")
        return default
    return lo, hi_v


def _mapping(raw: Any, name: str, warnings: list[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        warnings.append(f"[{name}] 不是表，忽略")
        return {}
    return raw


def parse_config(data: dict[str, Any]) -> tuple[Config, list[str]]:
    """Build a :class:`Config` from already-parsed TOML data.

    Returns the config plus a list of human readable warnings for every value
    that was rejected and replaced by its default.
    """
    warnings: list[str] = []

    timeouts_raw = _mapping(data.get("timeouts"), "timeouts", warnings)
    com_timeout, ok_com = _as_int(
        timeouts_raw.get("com_timeout_ms", 8000), 8000, lo=100, hi=120_000
    )
    if not ok_com:
        warnings.append("timeouts.com_timeout_ms 非法，使用默认值 8000")
    search_timeout, ok_search = _as_int(
        timeouts_raw.get("search_timeout_ms", 3000), 3000, lo=100, hi=120_000
    )
    if not ok_search:
        warnings.append("timeouts.search_timeout_ms 非法，使用默认值 3000")

    humanize_raw = _mapping(data.get("humanize"), "humanize", warnings)
    enabled, ok_enabled = _as_bool(humanize_raw.get("enabled", True), True)
    if not ok_enabled:
        warnings.append("humanize.enabled 非法，使用默认值 True")
    jitter, ok_jitter = _as_int(
        humanize_raw.get("click_jitter_px", 3), 3, lo=0, hi=200
    )
    if not ok_jitter:
        warnings.append("humanize.click_jitter_px 非法，使用默认值 3")
    pre = _as_range(
        humanize_raw,
        "pre_click_delay_ms_min",
        "pre_click_delay_ms_max",
        (50, 200),
        hi=10_000,
        warnings=warnings,
        label="humanize.pre_click_delay_ms",
    )
    post = _as_range(
        humanize_raw,
        "post_click_delay_ms_min",
        "post_click_delay_ms_max",
        (50, 150),
        hi=10_000,
        warnings=warnings,
        label="humanize.post_click_delay_ms",
    )
    typing = _as_range(
        humanize_raw,
        "typing_delay_ms_min",
        "typing_delay_ms_max",
        (30, 120),
        hi=10_000,
        warnings=warnings,
        label="humanize.typing_delay_ms",
    )
    focus_settle, ok_settle = _as_int(
        humanize_raw.get("focus_settle_ms", 80), 80, lo=0, hi=5_000
    )
    if not ok_settle:
        warnings.append("humanize.focus_settle_ms 非法，使用默认值 80")

    inspect_raw = _mapping(data.get("inspect"), "inspect", warnings)
    max_depth, ok_depth = _as_int(
        inspect_raw.get("max_depth", 4), 4, lo=1, hi=12
    )
    if not ok_depth:
        warnings.append("inspect.max_depth 非法，使用默认值 4")
    include_disabled, ok_disabled = _as_bool(
        inspect_raw.get("include_disabled", False), False
    )
    if not ok_disabled:
        warnings.append("inspect.include_disabled 非法，使用默认值 False")

    locate_raw = _mapping(data.get("locate"), "locate", warnings)
    priority = _parse_priority(locate_raw.get("priority"), warnings)
    search_depth, ok_search_depth = _as_int(
        locate_raw.get("search_depth", 8), 8, lo=1, hi=20
    )
    if not ok_search_depth:
        warnings.append("locate.search_depth 非法，使用默认值 8")

    tree_raw = _mapping(data.get("tree"), "tree", warnings)
    max_children, ok_max_children = _as_int(
        tree_raw.get("max_children", 100), 100, lo=0, hi=5000
    )
    if not ok_max_children:
        warnings.append("tree.max_children 非法，使用默认值 100")

    cache_raw = _mapping(data.get("cache"), "cache", warnings)
    cache_enabled, ok_cache_enabled = _as_bool(
        cache_raw.get("enabled", True), True
    )
    if not ok_cache_enabled:
        warnings.append("cache.enabled 非法，使用默认值 True")
    cache_ttl, ok_cache_ttl = _as_int(
        cache_raw.get("ttl_ms", 5000), 5000, lo=0, hi=600_000
    )
    if not ok_cache_ttl:
        warnings.append("cache.ttl_ms 非法，使用默认值 5000")
    cache_entries, ok_cache_entries = _as_int(
        cache_raw.get("max_entries", 256), 256, lo=0, hi=10_000
    )
    if not ok_cache_entries:
        warnings.append("cache.max_entries 非法，使用默认值 256")

    config = Config(
        timeouts=TimeoutsConfig(
            com_timeout_ms=com_timeout, search_timeout_ms=search_timeout
        ),
        humanize=HumanizeConfig(
            enabled=enabled,
            click_jitter_px=jitter,
            pre_click_delay_ms_min=pre[0],
            pre_click_delay_ms_max=pre[1],
            post_click_delay_ms_min=post[0],
            post_click_delay_ms_max=post[1],
            typing_delay_ms_min=typing[0],
            typing_delay_ms_max=typing[1],
            focus_settle_ms=focus_settle,
        ),
        inspect=InspectConfig(
            max_depth=max_depth, include_disabled=include_disabled
        ),
        locate=LocateConfig(priority=priority, search_depth=search_depth),
        tree=TreeConfig(max_children=max_children),
        cache=CacheConfig(
            enabled=cache_enabled,
            ttl_ms=cache_ttl,
            max_entries=cache_entries,
        ),
    )
    return config, warnings


def _parse_priority(raw: Any, warnings: list[str]) -> tuple[str, ...]:
    default = ("automation_id", "name")
    if raw is None:
        return default
    if isinstance(raw, str):
        items: Iterable[Any] = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, list):
        items = raw
    else:
        warnings.append("locate.priority 非法，使用默认值 ['automation_id', 'name']")
        return default

    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            warnings.append("locate.priority 含非字符串项，使用默认值")
            return default
        key = item.strip().lower()
        if key not in LOCATE_FIELDS:
            warnings.append(
                f"locate.priority 含未知字段 {item!r}，使用默认值 ['automation_id', 'name']"
            )
            return default
        if key not in cleaned:
            cleaned.append(key)
    if not cleaned:
        warnings.append("locate.priority 为空，使用默认值 ['automation_id', 'name']")
        return default
    return tuple(cleaned)


def load_config(path: str | Path | None = None) -> tuple[Config, list[str]]:
    """Load configuration from ``path`` (defaults to ``config.toml`` at root).

    A missing file is not an error — defaults are returned.  A file that is not
    valid TOML raises :class:`ConfigError`.
    """
    target = Path(path) if path is not None else default_config_path()
    if not target.exists():
        return Config(), []
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise ConfigError(f"无法解析配置文件 {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件 {target} 的顶层结构必须是表")
    config, warnings = parse_config(raw)
    return replace(config, source=str(target)), warnings
