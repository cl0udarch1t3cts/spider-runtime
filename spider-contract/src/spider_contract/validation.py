"""The Executor's acceptance rules for a production record.

The Doctor applies the same function before publishing, so a scraper that
passes the Doctor's publish gate cannot be rejected by these rules in
production.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from spider_contract.records import ScrapedRecord, ValidationResult


class RecordExpectations(BaseModel):
    required_fields: list[str] = Field(default_factory=list)
    allowed_null_fields: list[str] = Field(default_factory=list)
    minimum_non_null_fields: int = 0
    allowed_source_hosts: list[str] = Field(default_factory=list)


def effective_expectations(
    validation: Mapping[str, Any] | None, website: str | None
) -> RecordExpectations:
    """The rules a run is checked against, given an entry's stored contract.

    Without explicit source hosts, provenance must come from the entry's own
    website host.
    """
    expectations = RecordExpectations.model_validate(dict(validation or {}))
    if not expectations.allowed_source_hosts:
        host = urlparse(website).hostname if website else None
        expectations.allowed_source_hosts = [host] if host else []
    return expectations


def _host_allowed(host: str, allowed_hosts: list[str]) -> bool:
    # www vs apex and subdomains of an allowed host's own domain are the same
    # publisher (www.example.com allows example.com and jobs.example.com);
    # anything on a foreign registrable domain still needs explicit listing.
    for allowed in allowed_hosts:
        base = allowed.lower().removeprefix("www.")
        if host == allowed.lower() or host == base or host.endswith(f".{base}"):
            return True
    return False


def validate_record(record: ScrapedRecord, expectations: RecordExpectations) -> ValidationResult:
    errors: list[str] = []
    non_null = 0
    for name, field in record.fields.items():
        if field.value is None:
            if field.source is not None:
                errors.append(f"field {name} is null but has provenance")
            # A null field the contract never mentioned is accepted: the record
            # schema grows new fields (e.g. JOBS) after an entry's contract was
            # activated, and a null carries no data to distrust. Fields the
            # contract requires are still enforced below.
            continue
        non_null += 1
        if not field.source:
            errors.append(f"field {name} has a value without provenance")
            continue
        parsed = urlparse(field.source)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not host:
            errors.append(f"field {name} source must be an absolute HTTP(S) URL")
            continue
        if expectations.allowed_source_hosts and not _host_allowed(
            host, expectations.allowed_source_hosts
        ):
            errors.append(f"field {name} source host {host} is not allowed")
    for name in expectations.required_fields:
        field = record.fields.get(name)
        if field is None or field.value is None:
            errors.append(f"required field {name} is null")
    if non_null < expectations.minimum_non_null_fields:
        errors.append(
            f"record has {non_null} non-null fields; minimum is {expectations.minimum_non_null_fields}"
        )
    errors.extend(record.errors)
    return ValidationResult(valid=not errors, non_null_field_count=non_null, errors=errors)
