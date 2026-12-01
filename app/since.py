"""The `since` query parameter shared by the comment and revision lists (G8)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, Query

_DESCRIPTION = (
    "ISO 8601 timestamp. Only items created strictly after it are returned. "
    "A timestamp without an offset is read as UTC."
)


def parse_since(raw: str | None = Query(default=None, alias="since", description=_DESCRIPTION)) -> datetime | None:
    """Turn `?since=` into an aware datetime; a missing parameter is None, a bad one a 422.

    Only ISO 8601 is accepted: a bare number is not a timestamp here.
    """
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        raise HTTPException(
            status_code=422, detail="since must be an ISO 8601 timestamp, e.g. 2030-01-01T00:00:00Z",
        ) from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
