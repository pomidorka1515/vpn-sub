from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from db.schema import SCHEMA_STATEMENTS

if TYPE_CHECKING:
    from pathlib import Path

__all__: list[str] = ["create_legacy_schema", "drop_usage_cache_schema"]


def create_legacy_schema(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (1, 10)")
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)


def drop_usage_cache_schema(conn: sqlite3.Connection) -> None:
    """Remove v10 objects before reconstructing a legacy test database."""
    conn.executescript(
        """DROP TRIGGER usage_dirty_insert;
        DROP TRIGGER usage_dirty_delete;
        DROP TRIGGER usage_dirty_update;
        DROP TABLE usage_dirty;
        DROP INDEX idx_users_usage_main_recovery;
        DROP INDEX idx_users_usage_wl_recovery;"""
    )
