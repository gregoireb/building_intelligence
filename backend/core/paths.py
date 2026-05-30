"""Filesystem path constants shared across backend modules."""

from __future__ import annotations

from pathlib import Path

# These uppercase paths are computed once at import time from this file location.
# Assumed layout: <repo>/backend/core/paths.py
# - parents[2] -> <repo>
# If this module moves, update this calculation accordingly.
REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
_PROJECTS_DIRNAME = "projects"
_DB_FILENAME = "building_intelligence.sqlite3"

PROJECT_FILES_DIR = DATA_DIR / _PROJECTS_DIRNAME
DB_PATH = DATA_DIR / _DB_FILENAME
