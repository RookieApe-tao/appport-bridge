"""定位缓存（``[cache]``）的离线测试。

缓存的唯一存在理由是省掉每次定位那 ~2s 的整树枚举，所以这里用
``FakeBackend.load_calls`` 数「枚举了几次」来判断命中与否；同时用
``probe_calls`` 确认每一次命中都真的做了活体校验——没有校验的缓存命中
就是在赌，而赌错的代价是点到别的控件上。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from appport_bridge.config import CacheConfig, Config, parse_config
from appport_bridge.uia import ControlNotFoundError, UiaClient

WINDOW = "假记事本"


def _loads(fake_backend) -> int:
    """只数「真的枚举了子树」的次数——load_children 每次调用记一条。"""
    return len(fake_backend.load_calls)


def test_second_locate_hits_cache_without_reenumerating(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "hello", automation_id="SaveButton")
    assert _loads(fake_backend) == 1
    probes_after_first = len(fake_backend.probe_calls)

    client.set_text(WINDOW, "world", automation_id="SaveButton")
    assert _loads(fake_backend) == 1, "第二次定位不该再枚举整棵树"
    assert len(fake_backend.probe_calls) > probes_after_first, "命中前必须做活体校验"
    assert client._locate_cache.hits == 1


def test_cache_reports_located_by_from_the_original_lookup(
    client: UiaClient, fake_backend
):
    first = client.set_text(WINDOW, "a", automation_id="SaveButton")
    second = client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert first["located_by"] == second["located_by"] == "automation_id"


def test_stale_element_falls_back_to_full_walk(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    assert _loads(fake_backend) == 1

    # 元素还在，但身份变了：runtime id 换代 → 必须当陈旧处理
    fake_backend.rebuild_windows()
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 2, "陈旧缓存必须回退到全量枚举"
    assert client._locate_cache.stale >= 1


def test_vanished_element_falls_back_to_full_walk(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    fake_backend.elements_gone = True
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 2


def test_rebuilt_window_never_hits_the_old_control(client: UiaClient, fake_backend):
    """窗口重建后即使同名控件还在，也不许把缓存的旧元素当成新元素。"""
    client.click_control(WINDOW, automation_id="SaveButton")
    first = fake_backend.clicked[-1]

    fake_backend.rebuild_windows()
    client.click_control(WINDOW, automation_id="SaveButton")
    second = fake_backend.clicked[-1]

    assert _loads(fake_backend) == 2
    assert first is not second


def test_cache_can_be_disabled(fake_backend, mover):
    from dataclasses import replace as _replace

    from appport_bridge.config import Config

    base = Config()
    config = _replace(
        base,
        humanize=_replace(base.humanize, enabled=False, focus_settle_ms=0),
        cache=CacheConfig(enabled=False),
    )
    client = UiaClient(config, backend=fake_backend)
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 2, "关掉缓存后每次都要重新枚举"
    assert client._locate_cache.hits == 0
    assert fake_backend.probe_calls == []


def test_ttl_zero_disables_expiry(client: UiaClient, fake_backend):
    client._locate_cache.config = replace(client._locate_cache.config, ttl_ms=0)
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 1


def test_expired_entry_is_dropped(fake_backend, mover):
    base = Config()
    config = replace(
        base,
        humanize=replace(base.humanize, enabled=False, focus_settle_ms=0),
        cache=CacheConfig(ttl_ms=1),
    )
    client = UiaClient(config, backend=fake_backend)
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    import time

    time.sleep(0.02)
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 2
    assert client._locate_cache.stale >= 1


def test_max_entries_zero_disables_cache(fake_backend):
    base = Config()
    config = replace(
        base,
        humanize=replace(base.humanize, enabled=False, focus_settle_ms=0),
        cache=CacheConfig(max_entries=0),
    )
    client = UiaClient(config, backend=fake_backend)
    assert client._locate_cache.enabled is False
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert _loads(fake_backend) == 2


def test_target_that_is_the_window_itself_is_not_cached(client: UiaClient, fake_backend):
    """没有 locator 且窗口内没有文本控件时兜底到根节点，缓存整棵树毫无意义。"""
    fake_backend.find_text_target = lambda node: None  # type: ignore[method-assign]
    client.read_value(WINDOW)
    assert len(client._locate_cache) == 0


def test_read_value_with_max_rows_bypasses_the_cache(client: UiaClient, fake_backend):
    """rows 依赖已物化的 children，命中缓存会把 rows 读成空。"""
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    before = _loads(fake_backend)
    client.read_value(WINDOW, automation_id="SaveButton", max_rows=5)
    assert _loads(fake_backend) > before, "max_rows>0 必须走全量枚举"


def test_read_value_snapshot_bypasses_the_cache(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    before = _loads(fake_backend)
    client.read_value(WINDOW, snapshot=True)
    assert _loads(fake_backend) > before, "snapshot 需要整棵树"


def test_missing_control_still_raises_on_cache_miss(client: UiaClient):
    with pytest.raises(ControlNotFoundError):
        client.click_control(WINDOW, automation_id="NoSuchControl")


def test_cache_config_parsed_from_toml():
    config, warnings = parse_config(
        {"cache": {"enabled": False, "ttl_ms": 1234, "max_entries": 7}}
    )
    assert warnings == []
    assert config.cache.enabled is False
    assert config.cache.ttl_ms == 1234
    assert config.cache.max_entries == 7


def test_cache_config_defaults_and_validation():
    default, _ = parse_config({})
    assert default.cache.enabled is True
    assert default.cache.ttl_ms == 5000
    assert default.cache.max_entries == 256

    broken, warnings = parse_config(
        {"cache": {"enabled": "yes", "ttl_ms": -1, "max_entries": "many"}}
    )
    assert broken.cache.enabled is True
    assert broken.cache.ttl_ms == 5000
    assert broken.cache.max_entries == 256
    assert any("cache.max_entries" in item for item in warnings)


# -- 窗口级缓存 ------------------------------------------------------------


def test_window_lookup_is_cached(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    calls_after_first = fake_backend.list_windows_calls
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert fake_backend.list_windows_calls == calls_after_first, "第二次不该再枚举桌面"
    assert client._locate_cache.window_hits == 1


def test_window_cache_drops_when_window_is_recreated(client: UiaClient, fake_backend):
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    calls_after_first = fake_backend.list_windows_calls

    fake_backend.rebuild_windows()
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert fake_backend.list_windows_calls > calls_after_first, "窗口重建后必须重新枚举"
    assert client._locate_cache.stale >= 1


def test_window_cache_disabled_reenumerates_every_time(fake_backend):
    base = Config()
    config = replace(
        base,
        humanize=replace(base.humanize, enabled=False, focus_settle_ms=0),
        cache=CacheConfig(enabled=False),
    )
    client = UiaClient(config, backend=fake_backend)
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    first = fake_backend.list_windows_calls
    client.set_text(WINDOW, "b", automation_id="SaveButton")
    assert fake_backend.list_windows_calls > first


def test_window_cache_is_dropped_when_probe_fails(client: UiaClient, fake_backend):
    """窗口层的探活也失败时，宁可重枚举一次，也不能拿着旧窗口节点干活。"""
    client.set_text(WINDOW, "a", automation_id="SaveButton")
    calls_after_first = fake_backend.list_windows_calls
    hits_after_first = client._locate_cache.window_hits
    assert hits_after_first == 0

    # 顶层窗口探活失效（窗口被关掉、或句柄背后的元素换了）：
    # 必须丢掉窗口缓存重新 list_windows，而不是继续用旧节点。
    fake_backend.probe_overrides["fake-notepad"] = None
    client.set_text(WINDOW, "b", automation_id="SaveButton")

    assert fake_backend.list_windows_calls > calls_after_first, "探活失败后必须重枚举桌面"
    assert client._locate_cache.window_hits == hits_after_first
