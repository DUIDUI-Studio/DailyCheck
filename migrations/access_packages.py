"""Additive master schema for dynamic packages; rollback keeps evidence."""
from __future__ import annotations

DDL = (
    """CREATE TABLE IF NOT EXISTS access_packages (
        role_id INTEGER PRIMARY KEY REFERENCES roles(id),
        version INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS access_bindings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        role_id INTEGER NOT NULL REFERENCES access_packages(role_id),
        subject_kind TEXT NOT NULL CHECK(subject_kind IN ('user', 'agent')),
        subject_id INTEGER NOT NULL,
        warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
        channel TEXT NOT NULL CHECK(channel IN ('web', 'mcp', 'actor')),
        starts_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        withdrawn_at TEXT,
        version INTEGER NOT NULL DEFAULT 1
    )""",
    """CREATE INDEX IF NOT EXISTS idx_access_bindings_subject
       ON access_bindings(subject_kind, subject_id, channel, warehouse_id)""",
    """CREATE TABLE IF NOT EXISTS access_canonical_origins (
        canonical_id INTEGER PRIMARY KEY REFERENCES canonical_items(id) ON DELETE CASCADE,
        warehouse_code TEXT NOT NULL REFERENCES warehouses(code)
    )""",
    """CREATE TABLE IF NOT EXISTS access_agent_warehouses (
        binding_id INTEGER NOT NULL REFERENCES access_bindings(id),
        warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
        PRIMARY KEY(binding_id, warehouse_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_access_one_agent_binding
       ON access_bindings(subject_id) WHERE subject_kind = 'agent'""",
    """CREATE TABLE IF NOT EXISTS access_changes (
        request_id TEXT PRIMARY KEY,
        actor_id INTEGER NOT NULL,
        request_ref TEXT NOT NULL,
        action TEXT NOT NULL,
        payload TEXT NOT NULL,
        preview TEXT NOT NULL,
        result TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending','applied','cancelled')),
        decided_by INTEGER,
        decided_at TEXT,
        created_at TEXT NOT NULL
    )""",
)


def registered_up(conn) -> None:
    for statement in DDL:
        conn.execute(statement)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_tokens)")}
    if cols and "permission_codes_json" not in cols:
        conn.execute("ALTER TABLE agent_tokens ADD COLUMN permission_codes_json TEXT")


def registered_down(conn) -> None:
    # A pre-v12 reader cannot enforce the dynamic or code/path intersection.
    # Revoke these credentials before a path-only reader can pick them up.
    conn.execute(
        """UPDATE access_bindings
           SET withdrawn_at=datetime('now'), version=version+1
           WHERE withdrawn_at IS NULL"""
    )
    conn.execute(
        """UPDATE access_changes SET status='cancelled', decided_at=datetime('now')
           WHERE status='pending'"""
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_tokens)")}
    if "revoked_at" in cols:
        conn.execute(
            """UPDATE agent_tokens SET revoked_at=datetime('now')
               WHERE revoked_at IS NULL AND
                 (permission_codes_json IS NOT NULL
                  OR id IN (SELECT subject_id FROM access_bindings WHERE subject_kind='agent'))"""
        )
