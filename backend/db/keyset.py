"""SQL fragments for keyset (cursor) pagination of list queries.

A page is read with `WHERE (k1, k2) < (%s, %s) ORDER BY k1 DESC, k2 DESC LIMIT %s` (or `>` and
ASC): the database stops after `limit` rows, whatever the size of the list. The key columns must
form a total order (the last one is unique) and every key column of one query must sort in the
same direction, so a row comparison expresses "after the last row seen".
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def keyset_condition(
    columns: Sequence[str], after: Sequence[Any] | None, *, descending: bool
) -> tuple[str, list[Any]]:
    """`(columns) < (after)` (descending) or `>` (ascending); `TRUE` on the first page."""
    if after is None:
        return "TRUE", []
    if len(after) != len(columns):
        raise ValueError("Keyset values do not match the key columns.")
    placeholders = ", ".join(["%s"] * len(columns))
    operator = "<" if descending else ">"
    return f"({', '.join(columns)}) {operator} ({placeholders})", list(after)


def limit_clause(limit: int | None) -> tuple[str, list[Any]]:
    """`LIMIT %s`, or nothing when `limit` is None (whole list, e.g. an export)."""
    if limit is None:
        return "", []
    return "LIMIT %s", [max(0, int(limit))]
