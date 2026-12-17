"""Modules API (ADR 0003, plan step 15): list modules, enable or disable them per tenant.

- `GET /api/v1/modules`: every module with its effective state for the tenant (any member; the
  frontend hides the tabs of disabled modules).
- `PUT /api/v1/admin/modules/{module_key}`: tenant admins (`tenant.manage_modules`) toggle a
  non-core module; audited. 404 for an unknown module, 409 for a core module or a dependency
  conflict. The CLI equivalent is `python -m backend.tenants enable-module|disable-module`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from backend.api.authorization import AuthContext, require_permission, require_tenant_member
from backend.api.dependencies import RequestConnection
from backend.api.schemas.modules import ModuleInfo, ModuleToggle
from backend.db.audit import record_event
from backend.db.modules import enabled_module_keys, set_module_enabled
from backend.db.tenancy import tenant_tx
from backend.modules import registry
from backend.modules.base import ModuleSpec

router = APIRouter(prefix="/api/v1", tags=["modules"])


def module_info(spec: ModuleSpec, enabled: frozenset[str]) -> ModuleInfo:
    return ModuleInfo(
        key=spec.key,
        name=spec.name,
        version=spec.version,
        description=spec.description,
        core=spec.core,
        default_enabled=spec.default_enabled,
        depends_on=list(spec.depends_on),
        enabled=spec.key in enabled,
        tools=[tool.name for tool in spec.tools],
    )


@router.get("/modules", response_model=list[ModuleInfo])
def get_modules(
    conn: RequestConnection, auth: Annotated[AuthContext, Depends(require_tenant_member())]
) -> list[ModuleInfo]:
    """Every module of the platform with its state for the current tenant."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        enabled = enabled_module_keys(conn)
    return [module_info(spec, enabled) for spec in registry.get_modules()]


@router.put("/admin/modules/{module_key}", response_model=ModuleInfo)
def put_module(
    module_key: str,
    payload: ModuleToggle,
    conn: RequestConnection,
    auth: Annotated[AuthContext, Depends(require_permission("tenant.manage_modules"))],
) -> ModuleInfo:
    """Enable or disable a module for the tenant (its data is kept when disabled)."""
    try:
        with tenant_tx(conn, auth.tenant):
            spec, previous = set_module_enabled(conn, module_key, payload.enabled)
            if previous != payload.enabled:
                record_event(
                    conn,
                    "tenant.manage_modules",
                    f"module:{spec.key}",
                    details={"enabled": payload.enabled, "previous": previous},
                )
            enabled = enabled_module_keys(conn)
    except registry.UnknownModuleError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Module not found."
        ) from exc
    except registry.ModuleError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return module_info(spec, enabled)
