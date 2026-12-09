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

from spider_contract.records import (
    OFFSITE_FIELDS,
    RECORD_FIELDS,
    ScrapedRecord,
    ValidationResult,
)
from spider_contract.shapes import shape_errors


class RecordExpectations(BaseModel):
    required_fields: list[str] = Field(default_factory=list)
    allowed_null_fields: list[str] = Field(default_factory=list)
    minimum_non_null_fields: int = 0
    allowed_source_hosts: list[str] = Field(default_factory=list)
    # Off in production, so scrapers activated before the canonical shapes keep
    # running (a legacy shape is a warning); the Doctor's publish gate sets it.
    strict_shapes: bool = False


def effective_expectations(
    validation: Mapping[str, Any] | None, website: str | None
) -> RecordExpectations:
    """The rules a run is checked against, given an entry's stored contract.

    Without explicit source hosts, provenance must come from the entry's own
    website host.
    """
    expectations = RecordExpectations.model_validate(dict(validation or {}))
    # Contracts stored before the field set was reduced still name retired
    # fields; only the current ones are enforced, and the minimum can't exceed
    # what is still required.
    expectations.required_fields = [f for f in expectations.required_fields if f in RECORD_FIELDS]
    expectations.allowed_null_fields = [
        f for f in expectations.allowed_null_fields if f in RECORD_FIELDS
    ]
    expectations.minimum_non_null_fields = min(
        expectations.minimum_non_null_fields, len(expectations.required_fields)
    )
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


def _url_host(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return parsed.scheme, (parsed.hostname or "").lower()


def validate_record(record: ScrapedRecord, expectations: RecordExpectations) -> ValidationResult:
    errors: list[str] = []
    warnings: list[str] = []
    non_null = 0
    allowed = expectations.allowed_source_hosts
    for name, field in record.fields.items():
        if name not in RECORD_FIELDS:
            # Retired field from a scraper activated before the reduction.
            continue
        if field.value is None:
            if field.source is not None or field.via is not None:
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
        scheme, host = _url_host(field.source)
        if scheme not in {"http", "https"} or not host:
            errors.append(f"field {name} source must be an absolute HTTP(S) URL")
            continue
        offsite = name in OFFSITE_FIELDS
        if field.via is not None and not offsite:
            errors.append(f"field {name} has via, which only MENU and JOBS may use")
        if allowed and not _host_allowed(host, allowed):
            if offsite and field.via:
                via_scheme, via_host = _url_host(field.via)
                if via_scheme not in {"http", "https"} or not via_host:
                    errors.append(f"field {name} via must be an absolute HTTP(S) URL")
                elif not _host_allowed(via_host, allowed):
                    errors.append(f"field {name} via host {via_host} is not allowed")
            else:
                hint = " (name the official page linking to it in via)" if offsite else ""
                errors.append(f"field {name} source host {host} is not allowed{hint}")
        for problem in shape_errors(name, field.value):
            message = f"field {name} shape: {problem}"
            (errors if expectations.strict_shapes else warnings).append(message)
    for name in expectations.required_fields:
        field = record.fields.get(name)
        if field is None or field.value is None:
            errors.append(f"required field {name} is null")
    if non_null < expectations.minimum_non_null_fields:
        errors.append(
            f"record has {non_null} non-null fields; minimum is {expectations.minimum_non_null_fields}"
        )
    errors.extend(record.errors)
    return ValidationResult(
        valid=not errors, non_null_field_count=non_null, errors=errors, warnings=warnings
    )
