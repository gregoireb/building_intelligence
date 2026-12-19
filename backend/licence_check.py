"""Third-party licence check (registry + Python and npm dependencies).

Checks `licences/registry.yaml` (datasets, emission-factor databases, models, external
services) and the licences of the installed Python dependencies (`backend/uv.lock`) and of the
npm production dependencies (`frontend/package-lock.json`). Fails (exit code 1) when:

- a registry entry in use has a forbidden licence or `commercial_use: false`;
- a dependency is on the blocked list (Ultralytics, ...), whatever its metadata says;
- a dependency has a forbidden licence (AGPL, SSPL, non-commercial, research- or
  educational-only) and no unexpired exception in the registry;
- a dependency has no licence metadata and no override in the registry.

Exceptions carry a reason and a `review_by` date: an expired exception fails again, so an
accepted risk is re-examined instead of being forgotten.

Self-contained (standard library + PyYAML) so the frontend CI job can run it without the
backend environment. From `backend/`:

    uv run python -m backend.licence_check --skip-npm        # with PYTHONPATH=..
    uv run python licence_check.py --skip-npm
    uv run --no-project --with pyyaml python backend/licence_check.py --skip-python  # repo root

See docs/security.md, "Third-party licence registry".
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.metadata as importlib_metadata
import json
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = REPO_ROOT / "licences" / "registry.yaml"
DEFAULT_UV_LOCK = REPO_ROOT / "backend" / "uv.lock"
DEFAULT_PACKAGE_LOCK = REPO_ROOT / "frontend" / "package-lock.json"

# Forbidden licence families. Matched (case-insensitive) against the licence string of a
# registry entry or a dependency. Kept in code, not in the registry, so a registry edit cannot
# silently relax the policy: accepted cases go through a dated exception instead.
FORBIDDEN_LICENCE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAGPL|AFFERO", re.I), "AGPL (network copyleft)"),
    (re.compile(r"\bSSPL\b|SERVER SIDE PUBLIC", re.I), "SSPL (network copyleft)"),
    (re.compile(r"\bCC[- ]BY[- ](?:SA[- ])?NC\b|NON[- ]?COMMERCIAL", re.I), "non-commercial"),
    (
        re.compile(r"RESEARCH[- ](?:USE[- ])?ONLY|ACADEMIC[- ](?:USE[- ])?ONLY", re.I),
        "research-only",
    ),
    (re.compile(r"EDUCATIONAL[- ](?:USE[- ])?ONLY", re.I), "educational-only"),
)

# Packages refused whatever their metadata says and with no exception possible.
BLOCKED_PACKAGES: dict[tuple[str, str], str] = {
    ("pypi", "ultralytics"): "AGPL-3.0; SaaS/API use needs an Ultralytics Enterprise licence",
    ("npm", "ultralytics"): "AGPL-3.0; SaaS/API use needs an Ultralytics Enterprise licence",
}

ENTRY_REQUIRED_FIELDS = ("name", "kind", "licence", "source", "usage", "commercial_use", "status")
ENTRY_KINDS = {"dataset", "emission-factors", "model", "service", "runtime"}
ENTRY_STATUSES = {"in-use", "rejected"}
ECOSYSTEMS = {"pypi", "npm"}


@dataclass(frozen=True)
class Dependency:
    ecosystem: str  # "pypi" or "npm"
    name: str
    version: str
    licence: str  # "" when the package declares none


def normalize_name(ecosystem: str, name: str) -> str:
    """Normalise a package name for comparisons (PEP 503 for PyPI, lower-case for npm)."""
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name.lower()


def forbidden_reason(licence: str) -> str | None:
    """Return the forbidden family a licence string belongs to, or None when it is allowed."""
    for pattern, family in FORBIDDEN_LICENCE_PATTERNS:
        if pattern.search(licence or ""):
            return family
    return None


def _parse_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _exception_problem(exception: Any, today: dt.date) -> str | None:
    """Return why an exception block is unusable, or None when it is valid today."""
    if not isinstance(exception, Mapping):
        return "exception must be a mapping with 'reason' and 'review_by'"
    if not str(exception.get("reason") or "").strip():
        return "exception has no reason"
    review_by = _parse_date(exception.get("review_by"))
    if review_by is None:
        return "exception has no valid 'review_by' date (YYYY-MM-DD)"
    if review_by < today:
        return f"exception expired on {review_by.isoformat()}, review it"
    return None


# --- registry -----------------------------------------------------------------------------


def load_registry(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: the registry must be a mapping")
    return data


def check_registry_entries(registry: Mapping[str, Any], today: dt.date) -> list[str]:
    """Validate the datasets / models / services listed in the registry."""
    errors: list[str] = []
    entries = registry.get("entries") or []
    if not isinstance(entries, list):
        return ["registry: 'entries' must be a list"]
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            errors.append(f"registry entry #{index}: must be a mapping")
            continue
        label = f"registry entry '{entry.get('name', f'#{index}')}'"
        missing = [field for field in ENTRY_REQUIRED_FIELDS if entry.get(field) in (None, "")]
        if missing:
            errors.append(f"{label}: missing field(s) {', '.join(missing)}")
            continue
        name = str(entry["name"])
        if name.lower() in seen:
            errors.append(f"{label}: duplicate name")
        seen.add(name.lower())
        if entry["kind"] not in ENTRY_KINDS:
            errors.append(f"{label}: kind must be one of {sorted(ENTRY_KINDS)}")
        if entry["status"] not in ENTRY_STATUSES:
            errors.append(f"{label}: status must be one of {sorted(ENTRY_STATUSES)}")
            continue
        if not isinstance(entry["commercial_use"], bool):
            errors.append(f"{label}: commercial_use must be true or false")
            continue
        if entry["status"] == "rejected":
            if not str(entry.get("reason") or "").strip():
                errors.append(f"{label}: a rejected entry must say why ('reason')")
            continue

        problems = []
        family = forbidden_reason(str(entry["licence"]))
        if family:
            problems.append(f"forbidden licence '{entry['licence']}' ({family})")
        if entry["commercial_use"] is False:
            problems.append("commercial use not allowed")
        if not problems:
            continue
        if "exception" not in entry:
            errors.append(f"{label}: {'; '.join(problems)}")
            continue
        problem = _exception_problem(entry["exception"], today)
        if problem:
            errors.append(f"{label}: {'; '.join(problems)}; {problem}")
    return errors


def _index_by_package(
    items: Any, section: str, errors: list[str], required: Iterable[str]
) -> dict[tuple[str, str], Mapping[str, Any]]:
    index: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in items or []:
        if not isinstance(item, Mapping):
            errors.append(f"registry '{section}': every item must be a mapping")
            continue
        ecosystem, name = item.get("ecosystem"), item.get("name")
        if ecosystem not in ECOSYSTEMS or not name:
            errors.append(f"registry '{section}': needs 'ecosystem' (pypi|npm) and 'name'")
            continue
        missing = [field for field in required if not str(item.get(field) or "").strip()]
        if missing:
            errors.append(f"registry '{section}' {ecosystem}:{name}: missing {', '.join(missing)}")
            continue
        index[(ecosystem, normalize_name(ecosystem, str(name)))] = item
    return index


def check_dependencies(
    dependencies: Iterable[Dependency], registry: Mapping[str, Any], today: dt.date
) -> list[str]:
    """Check dependency licences against the policy, the overrides and the exceptions."""
    errors: list[str] = []
    overrides = _index_by_package(
        registry.get("overrides"), "overrides", errors, ("licence", "source")
    )
    exceptions = _index_by_package(registry.get("exceptions"), "exceptions", errors, ("reason",))

    for dep in dependencies:
        key = (dep.ecosystem, normalize_name(dep.ecosystem, dep.name))
        label = f"{dep.ecosystem} package {dep.name} {dep.version}".rstrip()
        if key in BLOCKED_PACKAGES:
            errors.append(f"{label}: blocked ({BLOCKED_PACKAGES[key]})")
            continue
        licence = dep.licence.strip()
        if not licence and key in overrides:
            licence = str(overrides[key]["licence"])
        if not licence:
            errors.append(
                f"{label}: no licence metadata; check it and add an 'overrides' entry"
            )
            continue
        family = forbidden_reason(licence)
        if family is None:
            continue
        # Overrides only fill missing metadata: a forbidden declared licence needs an exception.
        if key not in exceptions:
            errors.append(f"{label}: forbidden licence '{licence}' ({family})")
            continue
        problem = _exception_problem(exceptions[key], today)
        if problem:
            errors.append(f"{label}: forbidden licence '{licence}' ({family}); {problem}")
    return errors


# --- Python dependencies --------------------------------------------------------------------


def locked_python_packages(uv_lock: Path) -> dict[str, str]:
    """Return {normalised name: version} of the third-party packages pinned in uv.lock."""
    with uv_lock.open("rb") as handle:
        lock = tomllib.load(handle)
    packages: dict[str, str] = {}
    for package in lock.get("package", []):
        source = package.get("source", {})
        if "virtual" in source or "editable" in source:  # the project itself
            continue
        packages[normalize_name("pypi", package["name"])] = str(package.get("version", ""))
    return packages


def python_licence(metadata: Any) -> str:
    """Build a licence string from core metadata (PEP 639 expression, License, classifiers)."""
    expression = (metadata.get("License-Expression") or "").strip()
    if expression:
        return expression
    parts: list[str] = []
    licence = (metadata.get("License") or "").strip()
    if licence:
        # Only the first line: the field sometimes holds a full licence text, and the GPL-3.0
        # text itself mentions the Affero licence.
        parts.append(licence.splitlines()[0][:200])
    for classifier in metadata.get_all("Classifier") or []:
        if classifier.startswith("License ::"):
            parts.append(classifier.split("::")[-1].strip())
    return "; ".join(parts)


def installed_python_dependencies(uv_lock: Path) -> list[Dependency]:
    """Installed distributions that uv.lock pins (the environment `uv sync` built)."""
    locked = locked_python_packages(uv_lock)
    dependencies: list[Dependency] = []
    for distribution in importlib_metadata.distributions():
        name = distribution.metadata.get("Name") or ""
        if normalize_name("pypi", name) not in locked:
            continue
        dependencies.append(
            Dependency("pypi", name, distribution.version, python_licence(distribution.metadata))
        )
    return sorted(dependencies, key=lambda dep: normalize_name("pypi", dep.name))


# --- npm dependencies -----------------------------------------------------------------------


def _npm_licence_field(manifest: Mapping[str, Any]) -> str:
    licence = manifest.get("license")
    if isinstance(licence, Mapping):
        licence = licence.get("type")
    if not licence and isinstance(manifest.get("licenses"), list):  # legacy form
        names = [
            str(item.get("type") if isinstance(item, Mapping) else item)
            for item in manifest["licenses"]
        ]
        licence = " OR ".join(names)
    return str(licence or "").strip()


def npm_production_dependencies(package_lock: Path) -> list[Dependency]:
    """Production packages of a lockfile v2/v3; licence from the lock or node_modules."""
    lock = json.loads(package_lock.read_text(encoding="utf-8"))
    packages = lock.get("packages")
    if not isinstance(packages, Mapping):
        raise ValueError(f"{package_lock}: lockfileVersion 2 or 3 required ('packages' missing)")
    base = package_lock.parent
    dependencies: list[Dependency] = []
    for path, entry in packages.items():
        if not path or entry.get("dev") or entry.get("link"):
            continue
        name = entry.get("name") or path.rsplit("node_modules/", 1)[-1]
        licence = _npm_licence_field(entry)
        if not licence:
            manifest = base / path / "package.json"
            if manifest.is_file():
                licence = _npm_licence_field(json.loads(manifest.read_text(encoding="utf-8")))
        dependencies.append(Dependency("npm", name, str(entry.get("version", "")), licence))
    return sorted(dependencies, key=lambda dep: dep.name)


# --- CLI ------------------------------------------------------------------------------------


def run(
    registry_path: Path,
    *,
    uv_lock: Path | None,
    package_lock: Path | None,
    today: dt.date,
) -> tuple[list[str], dict[str, int]]:
    """Run every enabled check; return (errors, number of items checked per category)."""
    registry = load_registry(registry_path)
    errors = check_registry_entries(registry, today)
    counts = {"registry entries": len(registry.get("entries") or [])}
    dependencies: list[Dependency] = []
    if uv_lock is not None:
        python_deps = installed_python_dependencies(uv_lock)
        counts["Python packages"] = len(python_deps)
        dependencies += python_deps
    if package_lock is not None:
        npm_deps = npm_production_dependencies(package_lock)
        counts["npm production packages"] = len(npm_deps)
        dependencies += npm_deps
    errors += check_dependencies(dependencies, registry, today)
    return errors, counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--uv-lock", type=Path, default=DEFAULT_UV_LOCK)
    parser.add_argument("--package-lock", type=Path, default=DEFAULT_PACKAGE_LOCK)
    parser.add_argument(
        "--skip-python", action="store_true", help="Do not check installed Python packages."
    )
    parser.add_argument(
        "--skip-npm", action="store_true", help="Do not check npm production packages."
    )
    args = parser.parse_args(argv)

    errors, counts = run(
        args.registry,
        uv_lock=None if args.skip_python else args.uv_lock,
        package_lock=None if args.skip_npm else args.package_lock,
        today=dt.date.today(),
    )
    print("Checked " + ", ".join(f"{count} {what}" for what, count in counts.items()) + ".")
    if errors:
        print(f"\n{len(errors)} licence problem(s):", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Licence check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
