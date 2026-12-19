"""Unit tests for the third-party licence checker (backend/licence_check.py)."""

from __future__ import annotations

import datetime as dt
import json
from email.message import Message

import pytest

from backend import licence_check as lc
from backend.licence_check import Dependency

TODAY = dt.date(2026, 12, 19)


def _entry(**overrides):
    entry = {
        "name": "Some model",
        "kind": "model",
        "licence": "MIT",
        "source": "https://example.org",
        "usage": "tests",
        "commercial_use": True,
        "status": "in-use",
    }
    entry.update(overrides)
    return entry


# --- licence classification ---------------------------------------------------------------


@pytest.mark.parametrize(
    "licence",
    [
        "AGPL-3.0",
        "AGPL-3.0-only",
        "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License",
        "SSPL-1.0",
        "CC-BY-NC-4.0",
        "CC BY-NC-SA 4.0",
        "Other (Non-Commercial)",
        "Research only",
        "academic use only",
        "free version educational-only",
    ],
)
def test_forbidden_licences_are_detected(licence):
    assert lc.forbidden_reason(licence) is not None


@pytest.mark.parametrize(
    "licence",
    ["MIT", "Apache-2.0", "BSD-3-Clause", "LGPL-3.0-only", "GPL-3.0", "MPL-2.0", "CC-BY-4.0",
     "CC0-1.0", "PostgreSQL", ""],
)
def test_allowed_licences_pass(licence):
    assert lc.forbidden_reason(licence) is None


# --- registry entries ---------------------------------------------------------------------


def test_clean_registry_passes():
    assert lc.check_registry_entries({"entries": [_entry()]}, TODAY) == []


def test_in_use_entry_with_forbidden_licence_fails():
    errors = lc.check_registry_entries({"entries": [_entry(licence="CC-BY-NC-4.0")]}, TODAY)
    assert len(errors) == 1 and "non-commercial" in errors[0]


def test_in_use_entry_without_commercial_use_fails():
    errors = lc.check_registry_entries({"entries": [_entry(commercial_use=False)]}, TODAY)
    assert errors and "commercial use not allowed" in errors[0]


def test_valid_exception_accepts_entry():
    entry = _entry(
        commercial_use=False, exception={"reason": "being replaced", "review_by": "2027-01-31"}
    )
    assert lc.check_registry_entries({"entries": [entry]}, TODAY) == []


@pytest.mark.parametrize(
    "exception, message",
    [
        ({"reason": "x", "review_by": "2026-12-18"}, "expired"),
        ({"reason": "", "review_by": "2027-01-31"}, "no reason"),
        ({"reason": "x"}, "review_by"),
        ("yes", "mapping"),
    ],
)
def test_unusable_exception_fails(exception, message):
    entry = _entry(licence="AGPL-3.0", exception=exception)
    errors = lc.check_registry_entries({"entries": [entry]}, TODAY)
    assert len(errors) == 1 and message in errors[0]


def test_rejected_entry_is_documentation_but_needs_a_reason():
    codebrim = _entry(name="CODEBRIM", licence="Other (Non-Commercial)", commercial_use=False,
                      status="rejected")
    errors = lc.check_registry_entries({"entries": [codebrim]}, TODAY)
    assert errors and "reason" in errors[0]
    codebrim["reason"] = "non-commercial"
    assert lc.check_registry_entries({"entries": [codebrim]}, TODAY) == []


def test_entry_schema_is_validated():
    entries = [
        {"name": "Incomplete"},
        _entry(kind="weights"),
        _entry(name="X", status="maybe"),
        _entry(name="Y", commercial_use="yes"),
        _entry(name="Some model"),
    ]
    errors = lc.check_registry_entries({"entries": entries}, TODAY)
    assert any("missing field" in e for e in errors)
    assert any("kind must be" in e for e in errors)
    assert any("status must be" in e for e in errors)
    assert any("commercial_use must be" in e for e in errors)
    assert any("duplicate" in e for e in errors)


# --- dependencies -------------------------------------------------------------------------


def test_ultralytics_is_blocked_even_with_an_exception():
    registry = {
        "exceptions": [
            {"ecosystem": "pypi", "name": "Ultralytics", "reason": "x", "review_by": "2030-01-01"}
        ]
    }
    errors = lc.check_dependencies(
        [Dependency("pypi", "ultralytics", "8.3.0", "AGPL-3.0")], registry, TODAY
    )
    assert len(errors) == 1 and "blocked" in errors[0]


def test_forbidden_dependency_fails_without_exception():
    errors = lc.check_dependencies(
        [Dependency("npm", "some-lib", "1.0.0", "AGPL-3.0-or-later")], {}, TODAY
    )
    assert len(errors) == 1 and "AGPL" in errors[0]


def test_forbidden_dependency_accepted_by_dated_exception():
    registry = {
        "exceptions": [
            {"ecosystem": "pypi", "name": "PyMuPDF", "reason": "x", "review_by": "2027-03-31"}
        ]
    }
    deps = [Dependency("pypi", "pymupdf", "1.27", "GNU AFFERO GPL 3.0")]
    assert lc.check_dependencies(deps, registry, TODAY) == []
    assert lc.check_dependencies(deps, registry, dt.date(2027, 4, 1))  # expired


def test_missing_licence_needs_an_override():
    deps = [Dependency("npm", "left-pad", "1.3.0", "")]
    assert "no licence metadata" in lc.check_dependencies(deps, {}, TODAY)[0]
    registry = {
        "overrides": [
            {"ecosystem": "npm", "name": "left-pad", "licence": "WTFPL", "source": "https://x"}
        ]
    }
    assert lc.check_dependencies(deps, registry, TODAY) == []


def test_override_cannot_whitelist_a_declared_forbidden_licence():
    registry = {
        "overrides": [{"ecosystem": "npm", "name": "lib", "licence": "MIT", "source": "https://x"}]
    }
    deps = [Dependency("npm", "lib", "1.0.0", "AGPL-3.0")]
    assert lc.check_dependencies(deps, registry, TODAY)


def test_override_with_forbidden_licence_fails():
    registry = {
        "overrides": [
            {"ecosystem": "npm", "name": "lib", "licence": "CC-BY-NC-4.0", "source": "https://x"}
        ]
    }
    deps = [Dependency("npm", "lib", "1.0.0", "")]
    assert "non-commercial" in lc.check_dependencies(deps, registry, TODAY)[0]


# --- metadata readers ---------------------------------------------------------------------


def _metadata(**fields) -> Message:
    message = Message()
    for key, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            message[key.replace("_", "-")] = item
    return message


def test_python_licence_prefers_the_pep639_expression():
    meta = _metadata(License_Expression="MIT", License="whatever")
    assert lc.python_licence(meta) == "MIT"


def test_python_licence_keeps_first_line_and_classifiers():
    meta = _metadata(
        License="GNU GPL v3\n... see the GNU Affero General Public License ...",
        Classifier=["License :: OSI Approved :: GNU General Public License v3 (GPLv3)",
                    "Programming Language :: Python"],
    )
    licence = lc.python_licence(meta)
    assert licence == "GNU GPL v3; GNU General Public License v3 (GPLv3)"
    assert lc.forbidden_reason(licence) is None


def test_locked_python_packages_skips_the_project(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(
        'version = 1\n'
        '[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
        '[[package]]\nname = "Py_YAML"\nversion = "6.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    )
    assert lc.locked_python_packages(lock) == {"py-yaml": "6.0"}


def test_npm_production_dependencies(tmp_path):
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "frontend"},
            "node_modules/react": {"version": "18.3.1", "license": "MIT"},
            "node_modules/vite": {"version": "5.0.0", "dev": True, "license": "MIT"},
            "node_modules/@scope/lib": {"version": "1.0.0"},
            "node_modules/old": {"version": "0.1.0", "license": {"type": "BSD-2-Clause"}},
            "node_modules/legacy": {"version": "0.1.0", "licenses": [{"type": "MIT"}]},
            "node_modules/missing": {"version": "2.0.0"},
        },
    }
    (tmp_path / "package-lock.json").write_text(json.dumps(lock))
    manifest_dir = tmp_path / "node_modules" / "@scope" / "lib"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "package.json").write_text(json.dumps({"license": "Apache-2.0"}))

    deps = {d.name: d.licence for d in lc.npm_production_dependencies(tmp_path / "package-lock.json")}
    assert deps == {
        "react": "MIT",
        "@scope/lib": "Apache-2.0",
        "old": "BSD-2-Clause",
        "legacy": "MIT",
        "missing": "",
    }


def test_repository_registry_is_valid():
    registry = lc.load_registry(lc.DEFAULT_REGISTRY)
    assert lc.check_registry_entries(registry, TODAY) == []
    names = {entry["name"] for entry in registry["entries"]}
    assert {"BAAI/bge-m3", "sentence-transformers/all-MiniLM-L6-v2"} <= names
