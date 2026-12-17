"""Per-tenant module enablement (`tenant_modules`, ADR 0003, plan step 15).

Call inside `tenant_tx`: the table is tenant-owned with forced row-level security. A module
without a row follows its `default_enabled`; core modules are always on (see
`backend.modules.registry.effective_modules`). Disabling keeps the module's data.
"""

from __future__ import annotations

from typing import Any

from backend.db.database import Connection
from backend.modules import registry
from backend.modules.base import ModuleSpec


def module_overrides(conn: Connection) -> dict[str, dict[str, Any]]:
    """The current tenant's rows, by module key."""
    rows = conn.execute(
        "SELECT module_key, enabled, settings, updated_by, updated_at FROM tenant_modules ORDER BY module_key"
    ).fetchall()
    return {str(row["module_key"]): row for row in rows}


def enabled_module_keys(conn: Connection) -> frozenset[str]:
    """Effective enabled module keys of the current tenant."""
    rows = conn.execute("SELECT module_key, enabled FROM tenant_modules").fetchall()
    return registry.effective_modules(
        {str(row["module_key"]): bool(row["enabled"]) for row in rows}
    )


def set_module_enabled(conn: Connection, key: str, enabled: bool) -> tuple[ModuleSpec, bool]:
    """Enable or disable a module for the current tenant; returns the spec and the previous state.

    Raises `UnknownModuleError`, `CoreModuleError` or `ModuleDependencyError`.
    """
    current = enabled_module_keys(conn)
    spec = registry.check_toggle(key, enabled, current)
    previous = spec.key in current
    if not spec.core:
        conn.execute(
            """
            INSERT INTO tenant_modules (module_key, enabled)
            VALUES (%s, %s)
            ON CONFLICT (tenant_id, module_key)
            DO UPDATE SET enabled = EXCLUDED.enabled, updated_by = app_current_user(), updated_at = now()
            """,
            (spec.key, enabled),
        )
    return spec, previous
