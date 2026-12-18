"""core.json 目录的解析契约（spec §3/§2.1）。

JEV 服务已整体迁到 Core 的 ``jev-services.json``：``core.json`` 只剩 provider、
时段与日志后端三段，残留 ``jev`` 段必须启动失败（不是静默忽略）。
"""
import json

import pytest

from router.decision_log_limits import VICTORIA_LINE_LIMIT

from router.config_catalog import (
    PeripheralCatalog,
    load_peripheral_catalog,
    parse_log_store,
    parse_providers,
    parse_time_periods,
)

PROVIDER = {
    "name": "gateway",
    "base_url": "http://tf.test:8881/v1/",
    "key_env": "ROUTER_GATEWAY_API_KEY",
    "reasoning_format": "openai",
}


def test_providers_roundtrip_and_defaults():
    (provider,) = parse_providers([PROVIDER])
    assert provider == {
        "name": "gateway",
        "base_url": "http://tf.test:8881/v1",  # 尾斜杠去掉
        "key_env": "ROUTER_GATEWAY_API_KEY",
        "reasoning_format": "openai",
    }
    assert parse_providers(None) == ()


def test_providers_reject_bad_rows():
    with pytest.raises(ValueError, match="unknown"):
        parse_providers([dict(PROVIDER, extra=1)])
    with pytest.raises(ValueError, match="duplicate provider"):
        parse_providers([PROVIDER, PROVIDER])
    with pytest.raises(ValueError, match="invalid key_env"):
        parse_providers([dict(PROVIDER, key_env="1BAD-ENV")])
    with pytest.raises(ValueError, match="invalid reasoning_format"):
        parse_providers([dict(PROVIDER, reasoning_format="nope")])


def test_time_periods_reuse_period_rules():
    (period,) = parse_time_periods([{"name": "白天", "days": [0], "start": "09:00", "end": "18:00"}])
    assert period.name == "白天"
    with pytest.raises(ValueError, match="period"):
        parse_time_periods([{"name": "x", "days": [], "start": "09:00", "end": "18:00"}])


def test_load_missing_file_is_empty_catalog(tmp_path):
    catalog = load_peripheral_catalog(str(tmp_path / "absent.json"))
    assert catalog == PeripheralCatalog()


def test_load_invalid_json_raises(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not valid JSON"):
        load_peripheral_catalog(str(path))


def test_load_invalid_section_raises(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"providers": [{"name": "x"}]}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="invalid"):
        load_peripheral_catalog(str(path))


def test_load_rejects_residual_jev_section(tmp_path):
    """目录已迁到 jev-services.json：残留 ``jev`` 段必须启动失败并说明去向。"""
    path = tmp_path / "core.json"
    path.write_text(json.dumps({
        "providers": [PROVIDER],
        "jev": {"api_key_env": "ROUTER_JEV_API_KEY", "services": []},
    }), encoding="utf-8")
    with pytest.raises(RuntimeError, match="moved to jev-services.json"):
        load_peripheral_catalog(str(path))


def test_peripheral_catalog_has_no_jev_surface():
    """外围目录不再持有任何 JEV 服务投影（只经 /admin/jev* 代理 Core）。"""
    catalog = PeripheralCatalog()
    assert not hasattr(catalog, "jev_services")
    assert not hasattr(catalog, "jev_service")


# --- 回归：provider 文本字段与图内 runtime._text 规则同构（strip/非空/控制字符） ---

def test_provider_base_url_text_rules():
    with pytest.raises(ValueError, match="base_url"):
        parse_providers([dict(PROVIDER, base_url="")])
    with pytest.raises(ValueError, match="base_url"):
        parse_providers([dict(PROVIDER, base_url="   ")])
    with pytest.raises(ValueError, match="base_url"):
        parse_providers([dict(PROVIDER, base_url="http://tf.test/\x00v1")])
    # 图内规则先 strip：前后空白被裁掉，尾斜杠归一化仍然生效。
    (provider,) = parse_providers([dict(PROVIDER, base_url="  http://tf.test:8881/v1/  ")])
    assert provider["base_url"] == "http://tf.test:8881/v1"


def test_provider_name_is_not_whitespace_tolerant():
    # 目录比图内规则更严：带空白的 name 是配置错误，fail-closed。
    with pytest.raises(ValueError, match="invalid provider name"):
        parse_providers([dict(PROVIDER, name=" gateway ")])


# --- 回归：load_peripheral_catalog 的 JSON key 接线 + provider 查询返回副本 ---

def test_load_catalog_wires_providers_periods_and_logging(tmp_path):
    path = tmp_path / "core.json"
    path.write_text(json.dumps({
        "providers": [PROVIDER],
        "time_periods": [{"name": "白天", "days": [0], "start": "09:00", "end": "18:00"}],
        "logging": {"store": "victorialogs", "victorialogs": {"url": "http://vl.test"}},
    }), encoding="utf-8")
    catalog = load_peripheral_catalog(str(path))
    assert catalog.provider("gateway")["base_url"] == "http://tf.test:8881/v1"
    assert catalog.period_dicts()[0]["name"] == "白天"
    assert catalog.logging.store == "victorialogs"
    assert catalog.logging.victorialogs_url == "http://vl.test"
    assert catalog.logging.victorialogs_level == "full"


def test_provider_lookup_returns_copy():
    catalog = PeripheralCatalog(providers=parse_providers([PROVIDER]))
    looked_up = catalog.provider("gateway")
    looked_up["base_url"] = "http://mutated"
    assert catalog.provider("gateway")["base_url"] == "http://tf.test:8881/v1"


def test_log_store_defaults_to_memory():
    assert parse_log_store(None) == parse_log_store({})
    assert parse_log_store({}).store == "memory"


def test_victorialogs_level_defaults_to_full_and_accepts_little():
    assert parse_log_store({}).victorialogs_level == "full"
    parsed = parse_log_store({
        "store": "victorialogs",
        "victorialogs": {"url": "http://vl.test", "level": "little"},
    })
    assert parsed.victorialogs_level == "little"


@pytest.mark.parametrize("level", ["FULL", "compact", "", None, 1, True, []])
def test_invalid_victorialogs_level_fails_fast(level):
    with pytest.raises(ValueError, match=r"logging\.victorialogs\.level"):
        parse_log_store({"victorialogs": {"level": level}})


def test_remote_line_budget_is_independent_and_defaults_compatibly():
    assert parse_log_store({}).victorialogs_max_line_size_bytes == VICTORIA_LINE_LIMIT
    settings = parse_log_store({"victorialogs": {"max_line_size_bytes": 262144}})
    assert settings.victorialogs_max_line_size_bytes == 262144
    assert settings.cache_limit == 100
    assert settings.cache_bytes_limit == 64 * 1024 * 1024
    assert settings.victorialogs_level == "full"


@pytest.mark.parametrize("value", [0, -1, True, False, None, "262144", 1.5, [], {},
                                  VICTORIA_LINE_LIMIT + 1])
def test_invalid_remote_line_budget_fails_fast(value):
    with pytest.raises(ValueError, match="max_line_size_bytes"):
        parse_log_store({"victorialogs": {"max_line_size_bytes": value}})
