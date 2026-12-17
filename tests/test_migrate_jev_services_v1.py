import json

from scripts.migrate_jev_services_v1 import migrate_document


def test_migration_removes_only_retired_service_fields():
    source = {
        "kind": "routepilot-jev-services",
        "version": 1,
        "services": [{
            "id": "legacy",
            "token_id": 2,
            "base_url": "http://tf.test",
            "model": "m",
            "timeout_seconds": 10,
            "instructions": "旧版提示词",
            "state_template": "{request}",
            "input_tokens": 1024,
            "context_tokens": 4096,
        }],
    }

    migrated, removed = migrate_document(source)

    assert removed == 1
    assert "instructions" not in migrated["services"][0]
    assert source["services"][0]["instructions"] == "旧版提示词"
    assert json.loads(json.dumps(migrated)) == migrated
