"""Tests for config parsing and the humanization layer (no desktop needed)."""

from __future__ import annotations

import random
import textwrap
from dataclasses import replace

import pytest

from appport_bridge.config import (
    Config,
    ConfigError,
    default_config_path,
    load_config,
    parse_config,
)
from appport_bridge.humanize import (
    Humanize,
    HumanizeError,
    RecordingMover,
    _ease_in_out,
)


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


def test_defaults_when_no_file(tmp_path):
    config, warnings = load_config(tmp_path / "missing.toml")
    assert isinstance(config, Config)
    assert warnings == []
    assert config.timeouts.com_timeout_ms == 8000
    assert config.inspect.max_depth == 4
    assert config.humanize.enabled is True


def test_shipped_config_is_valid():
    path = default_config_path()
    config, warnings = load_config(path)
    assert warnings == []
    assert config.source is not None


def test_parse_overrides_values():
    config, warnings = parse_config(
        {
            "timeouts": {"com_timeout_ms": 1234, "search_timeout_ms": 999},
            "inspect": {"max_depth": 6, "include_disabled": True},
            "humanize": {"enabled": False, "typing_delay_ms_min": 5},
        }
    )
    assert warnings == []
    assert config.timeouts.com_timeout_ms == 1234
    assert config.timeouts.search_timeout_ms == 999
    assert config.inspect.max_depth == 6
    assert config.inspect.include_disabled is True
    assert config.humanize.enabled is False
    assert config.humanize.typing_delay_ms_min == 5


def test_invalid_values_fall_back_with_warning():
    config, warnings = parse_config(
        {
            "timeouts": {"com_timeout_ms": -5},
            "inspect": {"max_depth": 999},
        }
    )
    assert config.timeouts.com_timeout_ms == 8000
    assert config.inspect.max_depth == 4
    assert len(warnings) == 2
    assert all("使用默认值" in w for w in warnings)


def test_out_of_range_typing_delay_range_order_is_fixed():
    config, warnings = parse_config(
        {"humanize": {"typing_delay_ms_min": 200, "typing_delay_ms_max": 50}}
    )
    assert config.humanize.typing_delay_ms_min <= config.humanize.typing_delay_ms_max
    assert warnings


def test_toml_syntax_error_raises(tmp_path):
    broken = tmp_path / "broken.toml"
    broken.write_text("this is not = = toml", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(broken)
    assert excinfo.value.code == "CONFIG_ERROR"


def test_locate_priority_rejects_unknown_fields():
    config, warnings = parse_config(
        {"locate": {"priority": ["name", "bogus", "automation_id"]}}
    )
    # 含未知字段时整体回退默认顺序，并给出告警（提示用户改配置）
    assert config.locate.priority == ("automation_id", "name")
    assert any("bogus" in w for w in warnings)


def test_locate_priority_accepts_valid_order():
    config, warnings = parse_config({"locate": {"priority": ["name", "automation_id"]}})
    assert config.locate.priority == ("name", "automation_id")
    assert warnings == []


def test_locate_search_depth_is_independent_from_inspect_depth():
    # 定位深度必须能比展示深度更深，否则深层容器里的控件点不到。
    config, warnings = parse_config({"inspect": {"max_depth": 2}})
    assert config.inspect.max_depth == 2
    assert config.locate.search_depth == 8
    assert warnings == []

    config, warnings = parse_config({"locate": {"search_depth": 12}})
    assert config.locate.search_depth == 12
    assert warnings == []


def test_locate_search_depth_out_of_range_falls_back():
    config, warnings = parse_config({"locate": {"search_depth": 0}})
    assert config.locate.search_depth == 8
    assert any("search_depth" in w for w in warnings)


def test_tree_max_children_defaults_to_200():
    # Everything 这类大结果集窗口一次枚举上千个 ListItem 会超 com_timeout_ms，
    # 默认就给每层节点数一个上限。
    config, warnings = parse_config({})
    assert config.tree.max_children == 200
    assert warnings == []


def test_tree_max_children_zero_means_unlimited():
    config, warnings = parse_config({"tree": {"max_children": 0}})
    assert config.tree.max_children == 0
    assert warnings == []


def test_tree_max_children_out_of_range_falls_back():
    config, warnings = parse_config({"tree": {"max_children": 99999}})
    assert config.tree.max_children == 200
    assert any("max_children" in w for w in warnings)


def test_focus_settle_ms_is_configurable_and_validated():
    config, warnings = parse_config({"humanize": {"focus_settle_ms": 0}})
    assert config.humanize.focus_settle_ms == 0
    assert warnings == []

    config, warnings = parse_config({"humanize": {"focus_settle_ms": 99999}})
    assert config.humanize.focus_settle_ms == 80
    assert any("focus_settle_ms" in w for w in warnings)


# --------------------------------------------------------------------------
# humanize
# --------------------------------------------------------------------------


def test_ease_in_out_bounds():
    assert _ease_in_out(0.0) == 0.0
    assert _ease_in_out(1.0) == 1.0
    assert 0.0 < _ease_in_out(0.5) < 1.0


def test_disabled_humanize_is_instant_and_exact():
    slept: list[float] = []
    mover = RecordingMover()
    humanize = Humanize(
        config=replace(Config().humanize, enabled=False),
        sleep=slept.append,
        mover=mover,
    )
    info = humanize.click(100, 200)
    assert info["humanized"] is False
    assert info["clicked"] == [100, 200]
    assert mover.clicks() == [(100, 200)]
    assert slept == []


def test_enabled_humanize_jitters_and_eases():
    slept: list[float] = []
    mover = RecordingMover()
    cfg = replace(
        Config().humanize,
        enabled=True,
        click_jitter_px=5,
        pre_click_delay_ms_min=10,
        pre_click_delay_ms_max=10,
        post_click_delay_ms_min=20,
        post_click_delay_ms_max=20,
    )
    humanize = Humanize(config=cfg, sleep=slept.append, mover=mover, rand=lambda: random.Random(7))
    info = humanize.click(100, 200, start=(0, 0))
    clicked = mover.clicks()[0]
    assert abs(clicked[0] - 100) <= 5
    assert abs(clicked[1] - 200) <= 5
    assert info["steps"] == 12
    assert mover.positions()[-1] == clicked
    assert slept == [0.01, 0.02]


def test_move_steps_starts_near_origin_and_ends_at_target():
    humanize = Humanize(config=replace(Config().humanize, enabled=True))
    points = humanize.move_steps((0, 0), (100, 100), steps=10)
    assert len(points) == 10
    assert points[-1] == (100, 100)
    assert points[0][0] < 100


def test_type_text_counts_and_delays():
    typed: list[str] = []
    slept: list[float] = []
    cfg = replace(
        Config().humanize,
        enabled=True,
        typing_delay_ms_min=5,
        typing_delay_ms_max=5,
    )
    humanize = Humanize(config=cfg, sleep=slept.append)
    info = humanize.type_text("abc", type_fn=typed.append)
    assert typed == ["a", "b", "c"]
    assert info["chars"] == 3
    assert len(slept) == 3


def test_type_text_disabled_types_whole_string():
    typed: list[str] = []
    humanize = Humanize(config=replace(Config().humanize, enabled=False))
    info = humanize.type_text("abc", type_fn=typed.append)
    assert typed == ["abc"]
    assert info["humanized"] is False


def test_rand_must_return_random_instance():
    humanize = Humanize(
        config=replace(Config().humanize, enabled=True),
        rand=lambda: "not-a-random",
        sleep=lambda _: None,
        mover=RecordingMover(),
    )
    with pytest.raises(HumanizeError):
        humanize.jittered_point(1, 1)
