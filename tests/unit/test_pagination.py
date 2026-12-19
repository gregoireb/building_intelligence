"""Cursor encoding and keyset SQL fragments (backend/api/pagination.py, backend/db/keyset.py)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import HTTPException

from backend.api.pagination import decode_cursor, encode_cursor
from backend.db.keyset import keyset_condition, limit_clause

WHEN = datetime(2026, 12, 19, 10, 30, 1, 123456, tzinfo=timezone.utc)
USER = UUID("6b8f3a52-0f8e-4a3a-9d4a-2b3c4d5e6f70")


def test_cursor_round_trip_keeps_types_and_microseconds() -> None:
    cursor = encode_cursor("files", (WHEN, 42))
    assert "=" not in cursor and "/" not in cursor and "+" not in cursor
    assert decode_cursor("files", cursor, ("datetime", "int")) == (WHEN, 42)
    member = encode_cursor("members", ("ada@example.com", USER))
    assert decode_cursor("members", member, ("str", "uuid")) == ("ada@example.com", USER)


@pytest.mark.parametrize(
    ("kind", "types", "cursor"),
    [
        ("projects", ("datetime", "int"), encode_cursor("files", (WHEN, 1))),  # another list
        ("projects", ("datetime", "int"), encode_cursor("projects", (WHEN,))),  # wrong arity
        ("projects", ("datetime", "int"), encode_cursor("projects", ("yesterday", 1))),
        ("projects", ("datetime", "int"), encode_cursor("projects", ("2026-12-19T10:30:00", 1))),  # naive
        ("projects", ("datetime", "int"), encode_cursor("projects", (WHEN, "1"))),
        ("members", ("str", "uuid"), encode_cursor("members", ("a", "not-a-uuid"))),
        ("projects", ("int",), "!!!"),
        ("projects", ("int",), "bm90IGpzb24"),  # "not json"
    ],
)
def test_bad_cursors_are_400(kind: str, types: tuple, cursor: str) -> None:
    with pytest.raises(HTTPException) as caught:
        decode_cursor(kind, cursor, types)
    assert caught.value.status_code == 400


def test_keyset_condition() -> None:
    assert keyset_condition(("created_at", "id"), None, descending=True) == ("TRUE", [])
    assert keyset_condition(("created_at", "id"), (WHEN, 3), descending=True) == (
        "(created_at, id) < (%s, %s)",
        [WHEN, 3],
    )
    assert keyset_condition(("idp_value",), ("g",), descending=False) == ("(idp_value) > (%s)", ["g"])
    with pytest.raises(ValueError):
        keyset_condition(("a", "b"), (1,), descending=False)
    assert limit_clause(None) == ("", [])
    assert limit_clause(11) == ("LIMIT %s", [11])
