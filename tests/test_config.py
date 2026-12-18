import pytest

from router.config import Settings


def test_defaults():
    settings = Settings.from_env()
    assert settings.db_path == "router.db"
    # The peripheral has no graph client: graph_dir/graph_writer are retired
    # (the kernel owns graph JSON; its directory is graphs.directory in core.json).
    assert not hasattr(settings, "graph_dir")
    assert not hasattr(settings, "graph_writer")
    assert settings.port == 8400
    # C1/I5: the peripheral's public listener and its kernel-only internal
    # event receiver are separate listeners with separate settings.
    assert settings.host == "127.0.0.1"
    assert settings.internal_host == "127.0.0.1"
    assert settings.internal_port == 8402
    # v7: the peripheral has no JEV client (JEV administration is proxied to the
    # kernel) and no session-affinity capacity setting (the Core's SessionAffinity
    # uses its own default), so these legacy fields are retired.
    for retired in ("jev_url", "jev_model", "jev_timeout", "session_max_entries"):
        assert not hasattr(settings, retired), retired
    # I6: the JEV key belongs to the kernel only; the peripheral Settings must not
    # expose any key value or even the kernel's env-var name.
    assert not hasattr(settings, "jev_api_key")
    assert not hasattr(settings, "jev_api_key_env")
    assert not hasattr(settings, "tagger")


def test_env_override(monkeypatch):
    monkeypatch.setenv("ROUTER_DB", "/tmp/v3.db")
    monkeypatch.setenv("ROUTER_PORT", "9000")
    monkeypatch.setenv("ROUTER_HOST", "0.0.0.0")
    monkeypatch.setenv("ROUTER_INTERNAL_PORT", "9002")
    monkeypatch.setenv("ROUTER_INTERNAL_HOST", "10.0.0.7")
    monkeypatch.setenv("ROUTER_JEV_URL", "http://jev.test")
    monkeypatch.setenv("ROUTER_JEV_MODEL", "NeoHorse-Jev-4B")
    # I6: the peripheral never reads the kernel's JEV key.
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "secret")
    monkeypatch.setenv("ROUTER_JEV_TIMEOUT", "4.5")
    monkeypatch.setenv("ROUTER_SESSION_MAX_ENTRIES", "123")
    settings = Settings.from_env()
    assert settings.db_path == "/tmp/v3.db"
    assert settings.port == 9000
    assert settings.host == "0.0.0.0"
    assert settings.internal_port == 9002
    assert settings.internal_host == "10.0.0.7"
    # The retired env vars above stay dead: no Settings field reads them.
    for retired in ("jev_url", "jev_model", "jev_timeout", "session_max_entries"):
        assert not hasattr(settings, retired), retired
    assert not hasattr(settings, "jev_api_key")
    assert "secret" not in repr(settings)


def test_user_auth_defaults_and_override(monkeypatch):
    assert Settings().user_auth is True
    for name in ("ROUTER_USER_AUTH", "ROUTER_ADMIN_EMAIL", "ROUTER_ADMIN_PASSWORD", "ROUTER_SESSION_TTL_HOURS"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env().user_auth is True
    monkeypatch.setenv("ROUTER_USER_AUTH", "0")
    monkeypatch.setenv("ROUTER_ADMIN_EMAIL", "root@example.com")
    monkeypatch.setenv("ROUTER_ADMIN_PASSWORD", "root-pass-1")
    monkeypatch.setenv("ROUTER_SESSION_TTL_HOURS", "12")
    settings = Settings.from_env()
    assert settings.user_auth is False
    assert settings.admin_email == "root@example.com"
    assert settings.admin_password == "root-pass-1"
    assert settings.session_ttl_hours == 12


def test_retired_gateway_token_is_not_read(monkeypatch):
    """The split retires the shared gateway token: the env var must stay dead."""
    monkeypatch.setenv("ROUTER_GATEWAY_TOKEN", "gateway-secret")
    settings = Settings.from_env()
    assert not hasattr(settings, "gateway_token")
    assert "gateway-secret" not in repr(settings)


@pytest.mark.parametrize("name,value", [
    ("ROUTER_GRAPH_DIR", "/tmp/routing-graph"),
    ("ROUTER_GRAPH_WRITER", "0"),
])
def test_retired_graph_env_vars_are_rejected(monkeypatch, name, value):
    """Retired graph-location env vars fail fast instead of being silently ignored."""
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="retired") as excinfo:
        Settings.from_env()
    message = str(excinfo.value)
    assert name in message
    assert "graphs.directory" in message
    assert "core.json" in message


def test_empty_retired_graph_env_var_is_tolerated(monkeypatch):
    """An explicitly empty env var (e.g. chart default) is not a configuration."""
    monkeypatch.setenv("ROUTER_GRAPH_DIR", "")
    monkeypatch.setenv("ROUTER_GRAPH_WRITER", "")
    settings = Settings.from_env()
    assert not hasattr(settings, "graph_dir")
    assert not hasattr(settings, "graph_writer")
