"""Database checks run at API startup (replaces the former `init_db()`).

1. `DB_MIGRATE_ON_STARTUP=apply`: apply pending migrations as the owner role
   (`DATABASE_MIGRATION_URL`). Otherwise migrations are only verified.
2. Every migration on disk is applied unchanged (`backend.db.migrate.verify_migrations`).
3. The stored embedding dimension matches `EMBEDDING_MODEL`.
"""

from __future__ import annotations

import logging

from backend.core.config import settings
from backend.core.paths import PROJECT_FILES_DIR
from backend.db import migrate
from backend.db.database import check_embedding_dimension, get_connection

logger = logging.getLogger(__name__)


def prepare_database() -> None:
    """Apply (dev) or verify migrations, then check the stored schema matches the settings."""
    PROJECT_FILES_DIR.mkdir(parents=True, exist_ok=True)

    if settings.DB_MIGRATE_ON_STARTUP == "apply":
        applied = migrate.upgrade(settings.migration_database_url)
        if applied:
            logger.info("Applied %d migration(s): %s", len(applied), ", ".join(m.label for m in applied))

    conn = get_connection()
    try:
        migrate.verify_migrations(conn)
        check_embedding_dimension(conn)
    finally:
        conn.close()
