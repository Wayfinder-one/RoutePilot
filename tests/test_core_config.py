import json
import pytest
from router.core_config import CoreSettings


def write_config(tmp_path, value):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def test_core_settings_load_routepilot_sink(tmp_path):
    settings = CoreSettings.from_file(write_config(tmp_path, {
        "server": {"host": "0.0.0.0", "port": 8400},
        "graphs": {"directory": "/data/graphs"},
        "logging": {
            "type": "routepilot",
            "url": "http://console:8400/internal/v1/decision-logs",
            "timeout_ms": 1000,
        },
    }))
    assert settings.graph_dir == "/data/graphs"
    assert settings.logging.type == "routepilot"
    assert settings.logging.timeout_ms == 1000


def test_core_settings_allow_disabled_and_reject_unknown_sink(tmp_path):
    disabled = CoreSettings.from_file(write_config(tmp_path, {
        "graphs": {"directory": "/graphs"}, "logging": {"type": "disabled"},
    }))
    assert disabled.logging.url == ""
    with pytest.raises(ValueError, match="logging.type"):
        CoreSettings.from_file(write_config(tmp_path, {
            "logging": {"type": "victorialogs", "url": "http://logs:9428"},
        }))


def test_routepilot_sink_requires_http_url(tmp_path):
    with pytest.raises(ValueError, match="logging.url"):
        CoreSettings.from_file(write_config(tmp_path, {
            "logging": {"type": "routepilot", "url": "file:///tmp/log"},
        }))


def test_core_settings_reject_residual_jev_section(tmp_path):
    """JEV 目录已迁到 jev-services.json：残留段必须启动失败并说明去向。"""
    path = tmp_path / "core.json"
    path.write_text(json.dumps({
        "server": {"port": 8400},
        "jev": {"api_key_env": "K", "services": [{
            "id": "s1", "base_url": "http://jev.test", "model": "m",
        }]},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="moved to jev-services.json"):
        CoreSettings.from_file(str(path))


def test_core_settings_have_no_jev_or_key_env_fields():
    settings = CoreSettings()
    assert not hasattr(settings, "jev_services")
    assert not hasattr(settings, "jev_api_key_env")
    assert [field for field in settings.__dataclass_fields__
            if field.startswith("token_factory_")] == [
        "token_factory_base_url", "token_factory_admin_token",
        "token_factory_admin_user_id", "token_factory_timeout_seconds",
    ]


def test_from_environment_injects_token_factory_settings(tmp_path, monkeypatch):
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"graphs": {"directory": "/graphs"}}), encoding="utf-8")
    monkeypatch.setenv("ROUTER_CONFIG", str(path))
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_BASE_URL", "http://tf.test/")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "admin-token")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_TIMEOUT_SECONDS", "7.5")
    from router.core_config import from_environment

    settings = from_environment()
    assert settings.graph_dir == "/graphs"
    assert settings.token_factory_base_url == "http://tf.test/"
    assert settings.token_factory_admin_token == "admin-token"
    assert settings.token_factory_admin_user_id == 18
    assert settings.token_factory_timeout_seconds == 7.5
    # 凭据不得出现在 repr 里（日志/异常打印配置时不能泄漏）。
    assert "admin-token" not in repr(settings)
