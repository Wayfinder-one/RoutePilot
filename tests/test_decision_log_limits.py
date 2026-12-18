"""Client example contract: OSS example defaults, wire budget and cache budgets.

OSS adaptation: the public example defaults to the in-memory store (a safe
no-external-dependency default) and keeps the optional ``logging.victorialogs``
block pointing at the neutral compose service name; that block remains subject
to the VictoriaLogs client wire-budget contract.
"""
from __future__ import annotations

import json
from pathlib import Path

from router.config_catalog import parse_log_store

from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT,
    DEFAULT_CACHE_LIMIT,
    VICTORIA_LINE_LIMIT,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_EXAMPLE_CONFIG = REPO_ROOT / "configs" / "core.example.json"

def test_core_example_defaults_to_memory_with_a_public_victorialogs_wire_budget():
    raw = json.loads(CORE_EXAMPLE_CONFIG.read_text(encoding="utf-8"))["logging"]
    settings = parse_log_store(raw)
    assert settings.store == "memory"
    assert settings.victorialogs_url == "http://victorialogs:9428"
    assert settings.victorialogs_max_line_size_bytes == 256 * 1024
    assert settings.victorialogs_max_line_size_bytes < VICTORIA_LINE_LIMIT
    assert settings.victorialogs_level == "little"


def test_core_example_cache_budgets_match_the_defaults():
    logging_config = json.loads(
        CORE_EXAMPLE_CONFIG.read_text(encoding="utf-8"))["logging"]
    assert logging_config["cache_limit"] == DEFAULT_CACHE_LIMIT
    assert logging_config["cache_bytes_limit"] == DEFAULT_CACHE_BYTES_LIMIT
    assert logging_config["victorialogs"]["level"] == "little"
