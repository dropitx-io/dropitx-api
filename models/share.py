"""Pydantic models for the Share entity — create, update, response, search."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------------------
# Database row shape (read)
# ---------------------------------------------------------------------------

class ShareBase(BaseModel):
    """Fields that exist on a share row in Supabase."""
    slug: str
    filename: str
    storage_path: str
    content_text: str | None = None
    file_size: int | None = None
    mime_type: str
    delete_token: str
    user_id: str | None = None
    title: str | None = None
    custom_slug: str | None = None
    source: str | None = None
    is_private: bool = False
    password_hash: str | None = None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    view_count: int = 0
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # DXE1 ciphertext-only rows (enc_version set): the data key wrapped for the
    # owner travels next to the container; the server can never open it.
    enc_version: int | None = None
    dek_wrapped_owner: str | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # Download limit (A3)
    max_downloads: int | None = None
    download_count: int = 0
    # One-time download (file.io style)
    one_time_download: bool = False
    # Group (A1)
    group_id: str | None = None


class ShareResponse(ShareBase):
    """Share returned to the client — includes the id."""
    id: str


# ---------------------------------------------------------------------------
# Create / Update DTOs
# ---------------------------------------------------------------------------

class ShareCreate(BaseModel):
    """Payload for creating a new share."""
    content: str
    filename: str | None = None
    title: str | None = None
    custom_slug: str | None = None
    source: str | None = None
    is_private: bool = False
    password: str | None = Field(default=None, max_length=128)
    expires_in: int | None = Field(default=None, description="Seconds until expiry")
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # Download limit (A3)
    max_downloads: int | None = None
    # One-time download (file.io style)
    one_time_download: bool = False


class ShareUpdate(BaseModel):
    """Payload for updating an existing share."""
    content: str | None = None
    title: str | None = None
    is_private: bool | None = None
    password: str | None = Field(default=None, max_length=128)
    # E2E encryption (when updating encrypted content)
    encryption_iv: str | None = None
    encryption_salt: str | None = None


# ---------------------------------------------------------------------------
# Public metadata (GET /shares/{slug})
# ---------------------------------------------------------------------------

class GroupFile(BaseModel):
    """A sibling share in the same group, as listed on a share page."""
    slug: str
    filename: str | None = None
    mime_type: str | None = None
    file_size: int | None = None
    download_count: int = 0
    max_downloads: int | None = None
    has_password: bool = False
    is_private: bool = False
    burn_after_reading: bool = False
    one_time_download: bool = False

    @classmethod
    def from_row(cls, row: dict) -> GroupFile:
        return cls(
            slug=row["slug"],
            filename=row.get("filename"),
            mime_type=row.get("mime_type"),
            file_size=row.get("file_size"),
            download_count=row.get("download_count") or 0,
            max_downloads=row.get("max_downloads"),
            has_password=bool(row.get("password_hash")),
            is_private=bool(row.get("is_private")),
            burn_after_reading=bool(row.get("burn_after_reading")),
            one_time_download=bool(row.get("one_time_download")),
        )


class ShareMeta(BaseModel):
    """Share metadata and access state. Built field by field from a row, never dumped from it."""
    id: str
    slug: str
    filename: str | None = None
    title: str | None = None
    mime_type: str | None = None
    language: str | None = None
    file_size: int | None = None
    view_count: int = 0
    created_at: datetime
    expires_at: datetime | None = None
    is_private: bool = False
    has_password: bool = False
    burn_after_reading: bool = False
    burned: bool = False
    one_time_download: bool = False
    encrypted: bool = False
    enc_version: int | None = None
    dek_wrapped_owner: str | None = None
    is_owner: bool = False
    has_owner: bool = False
    group_id: str | None = None
    group_files: list[GroupFile] = []

    @classmethod
    def from_row(
        cls, row: dict, *, is_owner: bool, group_files: list[GroupFile] | None = None
    ) -> ShareMeta:
        return cls(
            id=str(row["id"]),
            slug=row["slug"],
            filename=row.get("filename"),
            title=row.get("title"),
            mime_type=row.get("mime_type"),
            language=row.get("language"),
            file_size=row.get("file_size"),
            view_count=row.get("view_count") or 0,
            created_at=row["created_at"],
            expires_at=row.get("expires_at"),
            is_private=bool(row.get("is_private")),
            has_password=bool(row.get("password_hash")),
            burn_after_reading=bool(row.get("burn_after_reading")),
            burned=bool(row.get("burned")),
            one_time_download=bool(row.get("one_time_download")),
            encrypted=bool(row.get("encrypted")),
            enc_version=row.get("enc_version"),
            dek_wrapped_owner=row.get("dek_wrapped_owner"),
            is_owner=is_owner,
            has_owner=bool(row.get("user_id")),
            group_id=row.get("group_id"),
            group_files=group_files or [],
        )


class ShareListResponse(BaseModel):
    """One page of the caller's own shares."""
    items: list[ShareMeta]
    total: int
    page: int
    limit: int


class FavoriteShare(ShareMeta):
    """A favorited share: its metadata plus when the caller bookmarked it."""
    favorited_at: datetime

    @classmethod
    def from_favorite(cls, share: dict, favorited_at: datetime, *, is_owner: bool) -> FavoriteShare:
        meta = ShareMeta.from_row(share, is_owner=is_owner)
        return cls(**meta.model_dump(), favorited_at=favorited_at)


class FavoriteStatus(BaseModel):
    """Whether the caller has a share favorited."""
    favorited: bool


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

class SearchResult(BaseModel):
    """A single search result row."""
    slug: str
    filename: str
    created_at: datetime
    view_count: int
    expires_at: datetime | None = None
    snippet: str = ""
    rank: float = 0.0


# ---------------------------------------------------------------------------
# Version History
# ---------------------------------------------------------------------------

class Author(BaseModel):
    """Who wrote some content: the user, the API key they used and that key's name at the time.

    All None for content written before authorship was recorded or through the web.
    """
    user_id: str | None = None
    key_id: str | None = None
    key_name: str | None = None


class ShareRevision(BaseModel):
    """A single revision snapshot."""
    id: str
    share_id: str
    revision: int
    content: str
    filename: str | None = None
    title: str | None = None
    created_at: datetime
    # Author of the content this snapshot holds
    author: Author = Field(default_factory=Author)

    @model_validator(mode="before")
    @classmethod
    def _author_from_columns(cls, data):
        if isinstance(data, dict) and "author" not in data:
            data = {**data, "author": Author(
                user_id=data.get("author_user_id"),
                key_id=data.get("author_key_id"),
                key_name=data.get("author_key_name"),
            )}
        return data


class RevisionListResponse(BaseModel):
    """Paginated list of revisions."""
    revisions: list[ShareRevision]
    total: int
