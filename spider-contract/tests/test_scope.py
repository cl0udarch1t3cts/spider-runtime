"""The record is reduced to OPENING_HOURS, MENU and JOBS.

Scrapers activated before the reduction still emit NAME, EMAIL and friends,
and their stored contracts still require them. Neither may turn into a
validation failure (that would queue a repair for every entry at once):
retired fields are ignored by validation and stripped before storage.
"""

from spider_contract import (
    RECORD_FIELDS,
    RecordExpectations,
    ScrapedRecord,
    effective_expectations,
    entry_contract_from_doctor_result,
    retain_record_fields,
    validate_record,
)

SITE = "https://www.example.com"


def record(fields: dict) -> ScrapedRecord:
    return ScrapedRecord(entry_id="example", website=SITE, fields=fields)


HOURS = {
    "regular_hours": {"MONDAY": [{"start": "08:00", "end": "17:00", "type": "OPEN"}]},
    "special_periods": [],
    "exceptions": [],
    "additional_texts": {"de": "", "fr": "", "en": "", "it": ""},
}


def test_record_fields_are_hours_menu_and_jobs() -> None:
    assert RECORD_FIELDS == ("OPENING_HOURS", "MENU", "JOBS")


def test_retired_fields_are_stripped_before_storage() -> None:
    legacy = record(
        {
            "NAME": {"value": "Example", "source": f"{SITE}/kontakt"},
            "EMAIL": {"value": "info@example.com", "source": f"{SITE}/kontakt"},
            "OPENING_HOURS": {"value": HOURS, "source": f"{SITE}/kontakt"},
        }
    )
    kept = retain_record_fields(legacy)
    assert set(kept.fields) == {"OPENING_HOURS"}
    assert set(legacy.fields) == {"NAME", "EMAIL", "OPENING_HOURS"}


def test_retired_fields_never_fail_validation() -> None:
    legacy = record(
        {
            "NAME": {"value": "Example", "source": "https://directory.example.org/x"},
            "PHONE_NUMBER": {"value": "044 000 00 00", "source": None},
            "OPENING_HOURS": {"value": HOURS, "source": f"{SITE}/kontakt"},
        }
    )
    result = validate_record(legacy, RecordExpectations(allowed_source_hosts=["www.example.com"]))
    assert result.valid, result.errors
    assert result.non_null_field_count == 1


def test_stored_contract_drops_retired_required_fields_and_caps_minimum() -> None:
    expectations = effective_expectations(
        {
            "required_fields": ["NAME", "EMAIL", "OPENING_HOURS"],
            "allowed_null_fields": ["DESCRIPTION", "JOBS"],
            "minimum_non_null_fields": 3,
            "allowed_source_hosts": ["www.example.com"],
        },
        SITE,
    )
    assert expectations.required_fields == ["OPENING_HOURS"]
    assert expectations.allowed_null_fields == ["JOBS"]
    assert expectations.minimum_non_null_fields == 1

    legacy = record(
        {
            "NAME": {"value": None, "source": None},
            "OPENING_HOURS": {"value": HOURS, "source": f"{SITE}/kontakt"},
        }
    )
    assert validate_record(legacy, expectations).valid


def test_doctor_result_contract_ignores_retired_fields() -> None:
    contract = entry_contract_from_doctor_result(
        {
            "metadata": {
                "website": SITE,
                "extracted_fields": ["NAME", "OPENING_HOURS", "MENU"],
                "null_fields": ["EMAIL", "JOBS"],
            }
        }
    )
    assert contract["validation"]["required_fields"] == ["OPENING_HOURS", "MENU"]
    assert contract["validation"]["allowed_null_fields"] == ["JOBS"]
    assert contract["validation"]["minimum_non_null_fields"] == 2


def test_doctor_result_with_only_retired_fields_sets_no_rules() -> None:
    contract = entry_contract_from_doctor_result(
        {"metadata": {"website": SITE, "extracted_fields": ["NAME"], "null_fields": []}}
    )
    assert contract == {"website": SITE}
