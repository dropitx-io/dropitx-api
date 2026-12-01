"""Pydantic models for API key management."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, Field, field_validator

KeyScope = Literal["read", "comment", "write", "delete", "share"]
KEY_SCOPES: tuple[str, ...] = get_args(KeyScope)


class ApiKeyCreate(BaseModel):
    """Payload for creating a new API key."""
    name: str = Field(min_length=1, max_length=100)
    team_id: str | None = None
    # Empty means every scope, so keys created without this field keep full access.
    scopes: list[KeyScope] = Field(default_factory=list)

    @field_validator("scopes")
    @classmethod
    def _once_each(cls, scopes: list[str]) -> list[str]:
        return list(dict.fromkeys(scopes))


class ApiKeyResponse(BaseModel):
    """API key returned to the client (never the full key)."""
    id: str
    name: str
    key_prefix: str
    team_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    last_used_at: datetime | None = None
    created_at: datetime


class ApiKeyCreateResponse(ApiKeyResponse):
    """Returned once after creation — includes the full raw key."""
    key: str
