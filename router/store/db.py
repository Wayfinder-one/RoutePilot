"""Peripheral SQLite schema.

v7 removed the SQLite decision-log tables (``request_logs``/``graph_snapshots``/
``request_snapshots``) and the JEV ``api_key`` column.  v8 removes the JEV
dual source of truth entirely: the ``jev_services`` catalog and the persistent
``breaker`` table are dropped — JEV administration lives in the kernel's
managed catalog (``/internal/v1/jev-services*``) and keys resolve only through
token-factory, so the peripheral keeps neither JEV rows nor breaker state.
Fresh installs create the v8 schema directly.  Existing installations are
upgraded in place through the continuous sequential chain v1→v2→…→v7→v8, so an
old database never has to be reset.  Historical decision logs are not migrated
anywhere (design §9); the stored JEV key was discarded at v7 and the retired
tables are dropped at v8 (design §7.2: only after the offline SQLite→Core JEV
migration produced the new catalog).  The v7→v8 drop is therefore gated:
``migrate()`` refuses to drop legacy ``jev_services`` rows unless the caller's
verification callback confirms the Core catalog and snapshot assembly; a
refusal rolls back the step and leaves the database at schema version 7.
"""
from __future__ import annotations

import json
import sqlite3

from router.jev.window import (
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_INPUT_TOKENS,
    MAX_TOKENS,
    MIN_CONTEXT_TOKENS,
    MIN_INPUT_TOKENS,
)

SCHEMA_VERSION = 8

#: 重建历史 ``jev_services`` 用的 v7 模板（仅 v6→v7 升级步骤引用）。
_JEV_SERVICES_TEMPLATE = """
    CREATE TABLE {table} (
        id TEXT PRIMARY KEY,
        base_url TEXT NOT NULL,
        model TEXT NOT NULL,
        key_env TEXT NOT NULL DEFAULT '',
        timeout_seconds REAL NOT NULL,
        instructions TEXT NOT NULL,
        state_template TEXT NOT NULL,
        input_tokens INTEGER NOT NULL,
        context_tokens INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    )
    """

#: 重建 ``jev_services`` 时显式复制的非密钥列（绝不含旧 ``api_key``）。
JEV_SERVICES_COLUMNS = (
    "id", "base_url", "model", "key_env", "timeout_seconds", "instructions",
    "state_template", "input_tokens", "context_tokens", "updated_at",
)

SCHEMA = (
    """
    CREATE TABLE providers (
        name TEXT PRIMARY KEY,
        base_url TEXT NOT NULL,
        key_env TEXT NOT NULL DEFAULT '',
        reasoning_format TEXT NOT NULL DEFAULT 'openai',
        api_key TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE models (
        id TEXT PRIMARY KEY,
        upstream TEXT NOT NULL,
        provider TEXT NOT NULL,
        profile TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)
    """,
    """
    CREATE TABLE time_periods (
        name TEXT PRIMARY KEY,
        days TEXT NOT NULL,
        start TEXT NOT NULL,
        end TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        detail TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_changes_ts ON changes(ts)
    """,
    """
    CREATE TABLE users (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'viewer',
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_login_at TEXT
    )
    """,
    """
    CREATE TABLE user_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_user_sessions_user ON user_sessions(user_id)
    """,
    """
    CREATE INDEX idx_user_sessions_exp ON user_sessions(expires_at)
    """,
)

# --------------------------------------------------------------------------- #
# Historical (v1–v7) DDL, kept only so existing databases can be upgraded in
# place.  A fresh install never creates these tables; the decision-log tables
# are dropped by the v6→v7 cleanup and ``jev_services`` by the v7→v8 cleanup.
# --------------------------------------------------------------------------- #

# v5：请求图快照。图按内容 SHA-256 去重，trace 单独按请求 ID 保存；
# ``request_logs`` 仍然只有轻量账本列。
GRAPH_SNAPSHOTS_DDL = """
    CREATE TABLE graph_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        tree_id TEXT,
        snapshot_revision TEXT,
        graph TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """
REQUEST_SNAPSHOTS_DDL = """
    CREATE TABLE request_snapshots (
        request_id TEXT PRIMARY KEY,
        graph_snapshot_id TEXT NOT NULL,
        trace TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """
REQUEST_SNAPSHOTS_INDEX_DDL = """
    CREATE INDEX idx_request_snapshots_graph ON request_snapshots(graph_snapshot_id)
    """

# v6：多 JEV 服务目录。窗口属于服务本身；``api_key`` 只存于数据库（v7 重建时丢弃）。
JEV_SERVICES_V6_DDL = """
    CREATE TABLE jev_services (
        id TEXT PRIMARY KEY,
        base_url TEXT NOT NULL,
        model TEXT NOT NULL,
        key_env TEXT NOT NULL DEFAULT '',
        api_key TEXT NOT NULL DEFAULT '',
        timeout_seconds REAL NOT NULL,
        instructions TEXT NOT NULL,
        state_template TEXT NOT NULL,
        input_tokens INTEGER NOT NULL,
        context_tokens INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    )
    """


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def legacy_tree_ids(conn: sqlite3.Connection) -> list[str]:
    """Historical ``routing_trees`` ids that still hold the pre-graph document shape.

    The old driver refused to continue the chain while such rows existed: the new
    graph runtime cannot read them, and silently rewriting them would lose the
    operator's routing configuration.  A row is legacy unless its ``root`` column
    parses as a JSON object carrying ``root.type == "graph"`` (unparsable JSON,
    plain config objects and missing ``root`` all count as legacy).
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'routing_trees'"
    ).fetchone() is None:
        return []
    legacy = []
    for row in conn.execute("SELECT id, root FROM routing_trees ORDER BY id"):
        # 位置索引同时兼容 connect() 的 sqlite3.Row 与裸 sqlite3.Connection 的行元组。
        try:
            root_type = json.loads(row[1]).get("root", {}).get("type")
        except (ValueError, AttributeError, IndexError, TypeError):
            root_type = None
        if root_type != "graph":
            legacy.append(row[0])
    return legacy


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not row[0].startswith("sqlite_")
    }


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _in_transaction(conn: sqlite3.Connection, action) -> None:
    previous_isolation = conn.isolation_level
    conn.isolation_level = None
    begun = False
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            begun = True
            action()
            conn.execute("COMMIT")
            begun = False
        except BaseException:
            if begun:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = previous_isolation


def _create_current_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA:
        conn.execute(statement)
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (SCHEMA_VERSION,))


# --------------------------------------------------------------------------- #
# Historical upgrade steps v1 → v6 (recovered verbatim from the pre-split chain;
# each step runs in its own transaction and records its own version row).
# --------------------------------------------------------------------------- #
def _upgrade_v1_to_v2(conn: sqlite3.Connection) -> None:
    if "waves" not in _column_names(conn, "request_logs"):
        conn.execute("ALTER TABLE request_logs ADD COLUMN waves INTEGER")
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (2,))


def _upgrade_v2_to_v3(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (3,))


def _upgrade_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Drop the retired config-revision ledger; refuse to lose unexported rows."""
    if "config_revisions" in _table_names(conn):
        rows = int(conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0])
        if rows:
            raise RuntimeError(
                f"config_revisions still holds {rows} row(s); export them before upgrading "
                "(for example: sqlite3 router.db \".mode insert config_revisions\" "
                "\"SELECT * FROM config_revisions;\" > config-revisions.sql), then "
                "DELETE FROM config_revisions and retry"
            )
        conn.execute("DROP INDEX IF EXISTS idx_config_revisions_kind")
        conn.execute("DROP TABLE config_revisions")
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (4,))


def _upgrade_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Add the request/graph snapshot tables; existing ledger rows stay intact."""
    existing = _table_names(conn)
    if "graph_snapshots" not in existing:
        conn.execute(GRAPH_SNAPSHOTS_DDL)
    if "request_snapshots" not in existing:
        conn.execute(REQUEST_SNAPSHOTS_DDL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_request_snapshots_graph "
        "ON request_snapshots(graph_snapshot_id)"
    )
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (5,))


def _int_setting(conn: sqlite3.Connection, tables: set[str], key: str, default: int) -> int:
    if "settings" not in tables:
        return default
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return int(str(row[0]).strip())
    except (TypeError, ValueError):
        return default


def _clamped_legacy_window(
    conn: sqlite3.Connection, tables: set[str]
) -> tuple[int, int]:
    """把 v5 ``settings`` 里的窗口值收口到严格 ``JevWindow`` 范围。

    旧运行时在读路径上容忍越界值（按 MIN/MAX 收口并保证 input <= context）；
    v6 的 ``JevService`` 对每一行严格校验。若迁移直接落库越界值，旧表被删后
    旧 JEV 读路径会永久 ValueError，所以这里用与旧读路径相同的
    收口规则先规范化。
    """
    context_tokens = min(
        MAX_TOKENS,
        max(MIN_CONTEXT_TOKENS,
            _int_setting(conn, tables, "jev_context_tokens", DEFAULT_CONTEXT_TOKENS)),
    )
    input_tokens = min(
        context_tokens,
        max(MIN_INPUT_TOKENS,
            _int_setting(conn, tables, "jev_input_tokens", DEFAULT_INPUT_TOKENS)),
    )
    return input_tokens, context_tokens


def _upgrade_v5_to_v6(conn: sqlite3.Connection) -> None:
    """Replace the singleton ``jev_config`` row with the multi-service catalog.

    旧单行配置一次性迁移为 ``default`` 服务并保留其已存密钥与窗口，随后删除
    ``jev_config``；这不是运行时兼容层，应用代码之后只读 ``jev_services``。

    legacy ``base_url`` 必须按 ``JevService``（``JevSettings``）的规范化规则落库
    （strip + 去掉末尾 ``/``）：``stored_api_key()`` 用精确的 base_url/model 比较
    判断已存密钥能否复用，原样复制带尾斜杠的旧地址会让「同一端点」被误判为不同
    端点，下一次只改元数据的 ``save(api_key=None)`` 就会清掉密钥。
    """
    tables = _table_names(conn)
    if "jev_services" not in tables:
        conn.execute(JEV_SERVICES_V6_DDL)
    if "jev_config" in tables:
        row = conn.execute("SELECT * FROM jev_config WHERE id = 1").fetchone()
        if row is not None:
            input_tokens, context_tokens = _clamped_legacy_window(conn, tables)
            conn.execute(
                "INSERT OR REPLACE INTO jev_services (id, base_url, model, key_env, "
                "api_key, timeout_seconds, instructions, state_template, input_tokens, "
                "context_tokens, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("default", str(row["base_url"]).strip().rstrip("/"), row["model"],
                 "ROUTER_JEV_API_KEY",
                 row["api_key"], row["timeout_seconds"], row["instructions"],
                 row["state_template"], input_tokens, context_tokens,
                 row["updated_at"]),
            )
        conn.execute("DROP TABLE jev_config")
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (6,))


# --------------------------------------------------------------------------- #
# Destructive v6 → v7 cleanup
# --------------------------------------------------------------------------- #
def _upgrade_v6_to_v7(conn: sqlite3.Connection) -> None:
    """Drop the SQLite decision logs and rebuild ``jev_services`` without a key.

    Destructive by design (design §9): historical decision logs/snapshots are
    not migrated anywhere, and the stored JEV key is discarded.  Only the
    explicit non-secret columns are copied, so no old key value can survive the
    rebuild.  (The rebuilt table itself is retired again by v7→v8: JEV keys now
    resolve only through the kernel catalog's token-factory ``token_id``.)
    """
    conn.execute("DROP INDEX IF EXISTS idx_request_logs_ts")
    conn.execute("DROP INDEX IF EXISTS idx_request_snapshots_graph")
    for table in ("request_snapshots", "graph_snapshots", "request_logs"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    if "api_key" in _column_names(conn, "jev_services"):
        columns = ", ".join(JEV_SERVICES_COLUMNS)
        conn.execute(_JEV_SERVICES_TEMPLATE.format(table="jev_services_v7"))
        conn.execute(
            f"INSERT INTO jev_services_v7 ({columns}) SELECT {columns} FROM jev_services")
        conn.execute("DROP TABLE jev_services")
        conn.execute("ALTER TABLE jev_services_v7 RENAME TO jev_services")
    # 字面量版本行：本步骤永远记 7，不随后续 SCHEMA_VERSION 漂移。
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (7,))


# --------------------------------------------------------------------------- #
# Destructive v7 → v8 cleanup: the JEV dual source of truth is gone
# --------------------------------------------------------------------------- #
def _legacy_jev_service_ids(conn: sqlite3.Connection) -> list[str]:
    """Ids of the legacy ``jev_services`` rows that v7→v8 would discard.

    An absent table means there is nothing left to lose (e.g. a partially built
    v7 database); an existing table with no rows is equally safe to drop.
    """
    if "jev_services" not in _table_names(conn):
        return []
    return [str(row[0]) for row in conn.execute(
        "SELECT id FROM jev_services ORDER BY id")]


def _upgrade_v7_to_v8(conn: sqlite3.Connection, *, verify=None) -> None:
    """Drop the retired ``jev_services`` catalog and persistent ``breaker``.

    JEV administration is kernel-managed (``/internal/v1/jev-services*`` →
    ``jev-services.json``; keys only via token-factory ``token_id``) and the
    execution breaker is in-process only, so neither table has a reader left.
    Everything else — accounts, Provider/Model catalog, time periods, audit
    ledger — is preserved untouched (design §7.2/§4.3).  Run only after the
    offline ``scripts/migrate_sqlite_jev_to_core.py`` migration produced the
    new Core catalog; the old rows (including any legacy key column) are
    discarded here, never copied forward.

    When legacy rows are still present the drop is refused unless ``verify`` is
    supplied and confirms (by returning normally) that the Core JEV catalog and
    snapshot assembly already cover every pending id.  The callback runs inside
    the caller's step transaction, so raising there rolls the whole step back and
    leaves schema version 7 with both tables intact.  An empty or absent
    ``jev_services`` table loses nothing and drops without ``verify``.
    """
    pending = _legacy_jev_service_ids(conn)
    if pending:
        if verify is None:
            raise RuntimeError(
                "refusing the v7→v8 SQLite migration: legacy jev_services rows "
                "would be dropped before the Core JEV catalog and snapshot "
                "assembly were verified (run scripts/migrate_sqlite_jev_to_core.py, "
                "start Core with the catalog and token-factory, then restart the "
                "peripheral): " + ", ".join(pending)
            )
        # Any exception here must propagate out of the enclosing step transaction
        # (migrate wraps this call in ``_in_transaction``): a failed verification
        # rolls back and leaves version 7 with jev_services/breaker untouched.
        verify(pending)
    conn.execute("DROP TABLE IF EXISTS jev_services")
    conn.execute("DROP TABLE IF EXISTS breaker")
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (8,))


#: One entry per historical step: target version → (function, tables that must
#: already exist before the step runs, whether the step must reject pre-graph
#: ``routing_trees`` documents).  The guards mirror the original sequential
#: driver: a malformed/partially-built database is rejected instead of being
#: silently rewritten, and the historically guarded v1→v2 / v2→v3 steps also
#: refuse old routing configs the graph runtime cannot read (explicit reset).
_UPGRADE_STEPS = {
    2: (_upgrade_v1_to_v2, {"routing_trees", "request_logs"}, True),
    3: (_upgrade_v2_to_v3, {"routing_trees", "request_logs"}, True),
    4: (_upgrade_v3_to_v4, {"request_logs", "settings"}, False),
    5: (_upgrade_v4_to_v5, {"request_logs"}, False),
    6: (_upgrade_v5_to_v6, set(), False),
    7: (_upgrade_v6_to_v7, {"jev_services"}, False),
    8: (_upgrade_v7_to_v8, set(), False),
}


def _reject_legacy_routing_trees(conn: sqlite3.Connection) -> None:
    """Refuse to continue while the old-format routing configs are still stored.

    Historical driver behaviour: the operator must explicitly export/reset those
    rows; the migration never guesses whether the old config can be discarded.
    """
    legacy = legacy_tree_ids(conn)
    if not legacy:
        return
    raise RuntimeError(
        "legacy routing trees require explicit reset; back up the database, then "
        "DELETE FROM routing_trees if these old routing configs are no longer needed: "
        + ", ".join(legacy)
    )


def migrate(conn: sqlite3.Connection, *, verify_jev_migration=None) -> None:
    """Bring ``conn`` to :data:`SCHEMA_VERSION` through the sequential chain.

    ``verify_jev_migration`` is the v7→v8 gate: when legacy ``jev_services`` rows
    are still present, the callback receives their ids inside the v7→v8 step
    transaction and must raise to refuse the drop (the step rolls back, leaving
    schema version 7 and both legacy tables intact).  It is never called for a
    fresh database, an already-v8 database, or a v7 database whose legacy table
    is empty/absent.  Chains starting below v7 that reach v8 with a legacy JEV
    row (e.g. a v5/v6 database) must supply it too.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    applied = int(conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0])
    if applied > SCHEMA_VERSION:
        raise RuntimeError("unsupported database schema; use a new database")
    if applied == SCHEMA_VERSION:
        return
    tables = _table_names(conn)
    existing = tables - {"schema_migrations"}
    if applied == 0:
        if existing:
            raise RuntimeError("unsupported database contents; use a new database")
        _in_transaction(conn, lambda: _create_current_schema(conn))
        return
    # Continuous chain: v(applied)→…→v8, one transaction (and one
    # ``schema_migrations`` row) per step; the destructive cleanups (v6→v7,
    # v7→v8) are never run after the loop.  v7→v8 is the one destructive step
    # gated on external verification: its ``verify_jev_migration`` callback runs
    # inside the step transaction, so raising there rolls the drop and the
    # version row back together and the database stays at schema version 7.
    for version in range(applied + 1, SCHEMA_VERSION + 1):
        step, required, reject_legacy_trees = _UPGRADE_STEPS[version]
        if not required <= tables:
            raise RuntimeError("unsupported database contents; use a new database")
        if reject_legacy_trees:
            _reject_legacy_routing_trees(conn)
        if version == 8:
            _in_transaction(conn, lambda: _upgrade_v7_to_v8(
                conn, verify=verify_jev_migration))
        else:
            _in_transaction(conn, lambda step=step: step(conn))
        tables = _table_names(conn)
