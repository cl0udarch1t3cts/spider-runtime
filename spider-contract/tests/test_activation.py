import pytest

from spider_contract import (
    RecordExpectations,
    effective_expectations,
    entry_contract_from_doctor_result,
    expectations_after_activation,
)

SITE = "https://www.example.ch/"


def result(**metadata):
    return {"status": "awaiting_review", "metadata": metadata}


def test_contract_from_explicit_field_lists() -> None:
    contract = entry_contract_from_doctor_result(
        result(website=SITE, extracted_fields=["OPENING_HOURS", "JOBS"], null_fields=["MENU"])
    )
    assert contract == {
        "website": SITE,
        "validation": {
            "required_fields": ["OPENING_HOURS", "JOBS"],
            "allowed_null_fields": ["MENU"],
            "minimum_non_null_fields": 2,
            "allowed_source_hosts": ["www.example.ch"],
        },
    }


def test_contract_from_live_run_fields_shape() -> None:
    contract = entry_contract_from_doctor_result(
        result(website=SITE, live_run_fields={"OPENING_HOURS": "Example", "MENU": None})
    )
    assert contract["validation"]["required_fields"] == ["OPENING_HOURS"]
    assert contract["validation"]["allowed_null_fields"] == ["MENU"]


def test_contract_without_field_lists_carries_only_the_website() -> None:
    assert entry_contract_from_doctor_result(result(homepage=SITE)) == {"website": SITE}


def test_contract_ignores_malformed_field_lists() -> None:
    contract = entry_contract_from_doctor_result(
        result(website=SITE, extracted_fields=["name"], null_fields=[])
    )
    assert "validation" not in contract


def test_contract_without_metadata_is_empty() -> None:
    assert entry_contract_from_doctor_result({"status": "awaiting_review"}) == {}


def test_contract_rejects_non_object_metadata() -> None:
    with pytest.raises(RuntimeError):
        entry_contract_from_doctor_result({"metadata": ["not", "an", "object"]})


def test_effective_expectations_default_to_the_entry_website_host() -> None:
    expectations = effective_expectations({"required_fields": ["OPENING_HOURS"]}, SITE)
    assert expectations == RecordExpectations(
        required_fields=["OPENING_HOURS"], allowed_source_hosts=["www.example.ch"]
    )


def test_effective_expectations_keep_explicit_hosts() -> None:
    expectations = effective_expectations({"allowed_source_hosts": ["example.ch"]}, SITE)
    assert expectations.allowed_source_hosts == ["example.ch"]


def test_effective_expectations_without_website_allow_no_host() -> None:
    assert effective_expectations(None, None).allowed_source_hosts == []


def test_activation_applies_the_result_contract_over_the_entry() -> None:
    entry = {"website": "https://old.example.ch/", "validation": {"required_fields": ["MENU"]}}
    expectations = expectations_after_activation(
        result(website=SITE, extracted_fields=["OPENING_HOURS"], null_fields=[]), entry
    )
    assert expectations.required_fields == ["OPENING_HOURS"]
    assert expectations.minimum_non_null_fields == 1
    assert expectations.allowed_source_hosts == ["www.example.ch"]


def test_activation_keeps_the_entry_rules_when_the_result_has_none() -> None:
    # The Executor only overwrites what the contract carries, so a repair
    # without field lists is still held to the entry's existing rules.
    entry = {
        "website": "https://old.example.ch/",
        "validation": {"required_fields": ["MENU"], "minimum_non_null_fields": 1},
    }
    expectations = expectations_after_activation(result(website=SITE), entry)
    assert expectations.required_fields == ["MENU"]
    assert expectations.minimum_non_null_fields == 1
    assert expectations.allowed_source_hosts == ["www.example.ch"]


def test_activation_of_a_new_entry_without_rules() -> None:
    expectations = expectations_after_activation(result(), None)
    assert expectations == RecordExpectations()
