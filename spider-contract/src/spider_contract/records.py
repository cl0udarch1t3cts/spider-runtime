"""The record a scraper emits, as both the Executor and the Doctor read it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field

# Upstream IDs are base64url-style and may start with "-"/"_" or contain inner
# spaces. Forbidden: a leading dot (dotfiles, ".."), an edge space, "/" anywhere
# - the ID becomes a single path segment under scrapers/ and tests/fixtures/.
EntryId = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-](?:[A-Za-z0-9 ._-]*[A-Za-z0-9._-])?$"),
]


def utcnow() -> datetime:
    return datetime.now(UTC)


class ScrapedField(BaseModel):
    value: Any = None
    source: str | None = None


class ScrapedRecord(BaseModel):
    entry_id: EntryId
    website: str | None = None
    fetched_at: datetime = Field(default_factory=utcnow)
    fields: dict[str, ScrapedField]
    errors: list[str] = Field(default_factory=list)


class ValidationResult(BaseModel):
    valid: bool
    non_null_field_count: int
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
