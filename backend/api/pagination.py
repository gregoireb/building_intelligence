"""Keyset (cursor) pagination of the /api/v1 list endpoints.

Every list endpoint takes two query parameters:

- `limit`: page size, default `PAGINATION_DEFAULT_LIMIT`, at most `PAGINATION_MAX_LIMIT`
  (a larger value is refused with 422);
- `cursor`: opaque token of the next page, as returned by the previous page.

The body stays a JSON array (backwards compatible). When more rows follow, the response carries
the next page's cursor in `X-Next-Cursor` and a `Link: <...>; rel="next"` header; the last page
has neither. A malformed cursor, or one issued by another endpoint, is refused with 400.

The cursor encodes the sort key of the last row of the page (for example `created_at` and `id`),
never a row offset, so pages stay consistent while rows are inserted or deleted. It is not a
secret nor a capability: queries still run under the caller's tenant (row-level security) and
permissions, so a forged cursor can only move the start of a page.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, TypeVar
from uuid import UUID

from fastapi import HTTPException, Query, Request, Response, status

from backend.core.config import settings

KeyType = Literal["int", "str", "datetime", "uuid"]
NEXT_CURSOR_HEADER = "X-Next-Cursor"
MAX_CURSOR_LENGTH = 1024
INVALID_CURSOR = "Invalid cursor."

Row = TypeVar("Row")


def _encode_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (int, str)):
        return value
    raise TypeError(f"Unsupported cursor value: {type(value).__name__}")


def _decode_value(value: Any, key_type: KeyType) -> Any:
    if key_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("int expected")
        return value
    if not isinstance(value, str):
        raise ValueError("string expected")
    if key_type == "datetime":
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("timezone-aware timestamp expected")
        return parsed
    if key_type == "uuid":
        return UUID(value)
    return value


def encode_cursor(kind: str, values: Sequence[Any]) -> str:
    """Opaque cursor: URL-safe base64 of `{"k": kind, "v": [...]}` without padding."""
    payload = json.dumps({"k": kind, "v": [_encode_value(v) for v in values]}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(kind: str, cursor: str, key_types: Sequence[KeyType]) -> tuple[Any, ...]:
    """The key values of `cursor`; 400 when it is malformed or was issued for another list."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("k") != kind:
            raise ValueError("cursor of another list")
        values = payload.get("v")
        if not isinstance(values, list) or len(values) != len(key_types):
            raise ValueError("wrong key length")
        return tuple(_decode_value(value, key_type) for value, key_type in zip(values, key_types, strict=True))
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_CURSOR) from exc


@dataclass(frozen=True)
class PageRequest:
    """One page to read: `limit` rows after the key `after` (None: the first page)."""

    kind: str
    limit: int
    after: tuple[Any, ...] | None = None

    @property
    def fetch_limit(self) -> int:
        """Rows to read: one more than the page, to know whether a next page exists."""
        return self.limit + 1

    def finish(
        self,
        rows: Sequence[Row],
        key: Callable[[Row], Sequence[Any]],
        request: Request,
        response: Response,
    ) -> list[Row]:
        """Cut `rows` (read with `fetch_limit`) to the page; set the next-page headers if any."""
        page = list(rows[: self.limit])
        if len(rows) > self.limit and page:
            cursor = encode_cursor(self.kind, key(page[-1]))
            response.headers[NEXT_CURSOR_HEADER] = cursor
            url = request.url.remove_query_params("before_id").include_query_params(
                cursor=cursor, limit=self.limit
            )
            response.headers["Link"] = f'<{url.path}?{url.query}>; rel="next"'
        return page


def page_params(kind: str, key_types: Sequence[KeyType]) -> Callable[..., PageRequest]:
    """FastAPI dependency reading `limit` and `cursor` for the list `kind`."""

    def dependency(
        limit: Annotated[
            int | None,
            Query(ge=1, description="Page size (default PAGINATION_DEFAULT_LIMIT, max PAGINATION_MAX_LIMIT)."),
        ] = None,
        cursor: Annotated[
            str | None,
            Query(
                max_length=MAX_CURSOR_LENGTH,
                description="Opaque cursor of the next page, from the X-Next-Cursor header of the previous one.",
            ),
        ] = None,
    ) -> PageRequest:
        size = settings.PAGINATION_DEFAULT_LIMIT if limit is None else limit
        if size > settings.PAGINATION_MAX_LIMIT:
            raise HTTPException(
                status_code=422,
                detail=f"limit must be at most {settings.PAGINATION_MAX_LIMIT}.",
            )
        after = decode_cursor(kind, cursor, key_types) if cursor else None
        return PageRequest(kind=kind, limit=size, after=after)

    return dependency
