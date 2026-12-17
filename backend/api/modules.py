"""Module gating dependencies (ADR 0003, plan step 15).

`get_enabled_modules` reads the tenant's effective module set once per request (FastAPI caches
dependencies per request). `require_module(key)` is attached to every router of a non-core
module (`backend/main.py`): a disabled module answers 404, as if it did not exist. Enablement is
independent of AUTH_ENFORCEMENT: it is a product state, not a permission.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, status

from backend.api.dependencies import RequestConnection, TenantDep
from backend.db.modules import enabled_module_keys
from backend.db.tenancy import tenant_tx


def get_enabled_modules(tenant: TenantDep, conn: RequestConnection) -> frozenset[str]:
    """Effective enabled module keys of the request's tenant."""
    with tenant_tx(conn, tenant, read_only=True):
        return enabled_module_keys(conn)


EnabledModules = Annotated[frozenset[str], Depends(get_enabled_modules)]


def require_module(key: str) -> Callable[..., None]:
    """404 unless module `key` is enabled for the request's tenant."""

    def _require_module(modules: EnabledModules) -> None:
        if key not in modules:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    _require_module.__name__ = f"require_module_{key}"
    return _require_module
