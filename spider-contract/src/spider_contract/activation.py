"""How a published Doctor result becomes an entry's production contract.

The Executor applies ``entry_contract_from_doctor_result`` when it activates
a Doctor commit: the returned keys overwrite the entry's ``website`` and
``validation``, and every later run is checked against
``effective_expectations`` of the result. ``expectations_after_activation``
composes both, so the Doctor can check a candidate against exactly the rules
it will meet in production.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from spider_contract.records import RECORD_FIELDS
from spider_contract.validation import RecordExpectations, effective_expectations

_METADATA_WEBSITE_KEYS = ("website", "official_website", "official_site", "homepage", "url")
_FIELD_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")


def entry_contract_from_doctor_result(result: Mapping[str, Any]) -> dict:
    """Best-effort extraction from free-form Hermes result metadata.

    The metadata dict is agent-authored and its shape varies between runs;
    activation must never be blocked by it. A usable website and a complete,
    valid field contract are applied when present, everything else is ignored.
    """
    metadata = result.get("metadata")
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        # RuntimeError, not TypeError: the Executor records a malformed handoff
        # as a poison task by catching RuntimeError.
        raise RuntimeError("Doctor result metadata must be an object")  # noqa: TRY004
    website = None
    parsed = None
    for key in _METADATA_WEBSITE_KEYS:
        candidate = metadata.get(key)
        candidate_parsed = urlparse(candidate) if isinstance(candidate, str) else None
        if (
            candidate_parsed is not None
            and candidate_parsed.scheme in {"http", "https"}
            and candidate_parsed.hostname
        ):
            website = candidate
            parsed = candidate_parsed
            break
    extracted = metadata.get("extracted_fields")
    null_fields = metadata.get("null_fields")
    live_run_fields = metadata.get("live_run_fields")
    if (
        not isinstance(extracted, list)
        and not isinstance(null_fields, list)
        and isinstance(live_run_fields, dict)
    ):
        extracted = [name for name, value in live_run_fields.items() if value is not None]
        null_fields = [name for name, value in live_run_fields.items() if value is None]
    if isinstance(extracted, list):
        extracted = [name for name in extracted if name in RECORD_FIELDS]
    if isinstance(null_fields, list):
        null_fields = [name for name in null_fields if name in RECORD_FIELDS]
    contract: dict = {}
    if website is not None:
        contract["website"] = website
    if (
        website is not None
        and isinstance(extracted, list)
        and isinstance(null_fields, list)
        and extracted
        and all(isinstance(value, str) and _FIELD_NAME.fullmatch(value) for value in extracted)
        and all(isinstance(value, str) and _FIELD_NAME.fullmatch(value) for value in null_fields)
        and len(extracted) == len(set(extracted))
        and len(null_fields) == len(set(null_fields))
        and not set(extracted) & set(null_fields)
    ):
        contract["validation"] = {
            "required_fields": extracted,
            "allowed_null_fields": null_fields,
            "minimum_non_null_fields": len(extracted),
            "allowed_source_hosts": [parsed.hostname.lower()],
        }
    return contract


def expectations_after_activation(
    result: Mapping[str, Any], entry: Mapping[str, Any] | None
) -> RecordExpectations:
    """The rules production runs will enforce once ``result`` is activated.

    ``entry`` is the entry as stored before activation; the contract derived
    from ``result`` overrides its ``website`` and ``validation`` exactly as the
    Executor's activation update does.
    """
    current = dict(entry or {})
    current.update(entry_contract_from_doctor_result(result))
    return effective_expectations(current.get("validation"), current.get("website"))
