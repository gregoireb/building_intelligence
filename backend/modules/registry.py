"""The module registry (ADR 0003, plan steps 14-16): every module the backend ships.

All modules ship in every deployment; which ones a tenant can use is runtime state
(`tenant_modules`, `backend.db.modules`). The registry answers, for a set of enabled module
keys: which routers are reachable, which agent tools exist, which connector ingests a source
type, and which hooks run.

The manifests are imported lazily (`get_modules()`), so route and pipeline files can import this
file without an import cycle.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Mapping, Set
from pathlib import Path

from backend.core import rbac
from backend.core.types import SourceType
from backend.modules.base import (
    HOOK_NAMES,
    ON_CHUNKS_PERSISTED,
    ON_PROJECT_CREATED,
    ChunksPersistedEvent,
    ConnectorFactory,
    ModuleSpec,
    ProjectCreatedEvent,
    ToolSpec,
)

logger = logging.getLogger(__name__)

MODULE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class ModuleError(ValueError):
    """Base class for refused module operations."""


class UnknownModuleError(ModuleError, LookupError):
    """The key names no module of the registry."""


class CoreModuleError(ModuleError):
    """Core modules are always enabled."""


class ModuleDependencyError(ModuleError):
    """Enabling needs a disabled dependency, or disabling would orphan an enabled dependent."""


class RegistryError(RuntimeError):
    """The registry itself is inconsistent (startup error)."""


@functools.cache
def get_modules() -> tuple[ModuleSpec, ...]:
    """Every module, core first; validated once."""
    from backend.modules import cadastre, carbon, core, corpora

    modules = (core.MODULE, carbon.MODULE, cadastre.MODULE, corpora.MODULE)
    validate(modules)
    return modules


def validate(modules: tuple[ModuleSpec, ...]) -> None:
    """Refuse duplicate keys, tools or connectors, unknown dependencies, hooks or permissions."""
    keys: set[str] = set()
    tools: set[str] = set()
    sources: set[SourceType] = set()
    for spec in modules:
        if not MODULE_KEY_RE.match(spec.key):
            raise RegistryError(f"Invalid module key {spec.key!r}.")
        if spec.key in keys:
            raise RegistryError(f"Duplicate module key {spec.key!r}.")
        keys.add(spec.key)
        for dep in spec.depends_on:
            if dep not in keys:  # dependencies are declared before their dependents
                raise RegistryError(
                    f"Module {spec.key!r} depends on {dep!r}, unknown or declared later."
                )
        for tool in spec.tools:
            if tool.name in tools:
                raise RegistryError(f"Duplicate agent tool {tool.name!r}.")
            tools.add(tool.name)
            unknown = [p for p in tool.permissions if p not in rbac.ALL_PERMISSIONS]
            if unknown or not tool.permissions:
                raise RegistryError(f"Tool {tool.name!r} has unknown or no permissions: {unknown}.")
        for source in spec.connectors:
            if source in sources:
                raise RegistryError(f"Two modules declare a connector for {source.value!r}.")
            sources.add(source)
        unknown_hooks = set(spec.hooks) - HOOK_NAMES
        if unknown_hooks:
            raise RegistryError(
                f"Module {spec.key!r} declares unknown hooks {sorted(unknown_hooks)}."
            )
        if spec.migrations_dir is not None and not Path(spec.migrations_dir).is_dir():
            raise RegistryError(f"Module {spec.key!r}: missing migrations directory.")


def get_module(key: str) -> ModuleSpec:
    for spec in get_modules():
        if spec.key == key:
            return spec
    raise UnknownModuleError(f"Unknown module '{key}'.")


def all_keys() -> frozenset[str]:
    return frozenset(spec.key for spec in get_modules())


def effective_modules(overrides: Mapping[str, bool]) -> frozenset[str]:
    """Enabled module keys from a tenant's `tenant_modules` rows (`module_key -> enabled`).

    Core modules are always on; a module without a row follows `default_enabled`; a module whose
    dependency is off is off too. Rows for modules no longer in the registry are ignored.
    """
    enabled: set[str] = set()
    for spec in get_modules():  # dependencies come first
        wanted = spec.core or overrides.get(spec.key, spec.default_enabled)
        if wanted and all(dep in enabled for dep in spec.depends_on):
            enabled.add(spec.key)
    return frozenset(enabled)


def check_toggle(key: str, enabled: bool, current: Set[str]) -> ModuleSpec:
    """Validate enabling or disabling `key` for a tenant whose effective set is `current`."""
    spec = get_module(key)
    if spec.core:
        if enabled:
            return spec
        raise CoreModuleError(f"'{key}' is a core module and cannot be disabled.")
    if enabled:
        missing = [dep for dep in spec.depends_on if dep not in current]
        if missing:
            raise ModuleDependencyError(f"Enable {', '.join(missing)} before '{key}'.")
    else:
        dependents = [s.key for s in get_modules() if key in s.depends_on and s.key in current]
        if dependents:
            raise ModuleDependencyError(f"Disable {', '.join(dependents)} before '{key}'.")
    return spec


def enabled_specs(enabled: Set[str] | None) -> tuple[ModuleSpec, ...]:
    """Specs of the enabled modules in registry order (None: every module)."""
    return tuple(
        spec for spec in get_modules() if enabled is None or spec.core or spec.key in enabled
    )


def tool_specs(enabled: Set[str] | None) -> tuple[ToolSpec, ...]:
    """Agent tools of the enabled modules, in registry order."""
    return tuple(tool for spec in enabled_specs(enabled) for tool in spec.tools)


def connector_factory(source_type: SourceType, enabled: Set[str] | None) -> ConnectorFactory:
    """The connector factory for a source type, from the enabled modules only."""
    for spec in enabled_specs(enabled):
        factory = spec.connectors.get(source_type)
        if factory is not None:
            return factory
    raise ValueError(f"Unsupported source type: {source_type.value}")


def dispatch_project_created(event: ProjectCreatedEvent, enabled: Set[str] | None) -> None:
    """Run `on_project_created` of the enabled modules; a failing hook is logged, not raised."""
    for spec in enabled_specs(enabled):
        hook = spec.hooks.get(ON_PROJECT_CREATED)
        if hook is None:
            continue
        try:
            hook(event)
        except Exception:  # noqa: BLE001 - side effects never fail the project creation
            logger.exception(
                "Module %s: %s failed for project %s.",
                spec.key,
                ON_PROJECT_CREATED,
                event.project_id,
            )


def dispatch_chunks_persisted(event: ChunksPersistedEvent, enabled: Set[str] | None) -> None:
    """Run `on_chunks_persisted` of the enabled modules inside the ingestion transaction."""
    for spec in enabled_specs(enabled):
        hook = spec.hooks.get(ON_CHUNKS_PERSISTED)
        if hook is not None:
            hook(event)
