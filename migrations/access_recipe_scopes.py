"""Store a scoped R&D binding against an existing master recipe version."""
from __future__ import annotations


def registered_up(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS access_recipe_scopes (
            binding_id INTEGER PRIMARY KEY REFERENCES access_bindings(id),
            anchor_version_id INTEGER NOT NULL REFERENCES recipe_versions(id),
            scope_kind TEXT NOT NULL CHECK(scope_kind IN ('recipe', 'version'))
        )"""
    )


def registered_down(conn):
    conn.execute(
        """UPDATE access_bindings SET withdrawn_at=datetime('now'), version=version+1
           WHERE withdrawn_at IS NULL AND id IN (SELECT binding_id FROM access_recipe_scopes)"""
    )
    conn.execute(
        """UPDATE access_changes SET status='cancelled', decided_at=datetime('now')
           WHERE status='pending' AND action='bind'
             AND json_extract(payload,'$.rd_scope') IS NOT NULL"""
    )
