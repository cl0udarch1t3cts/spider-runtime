"""Canonical value shapes of OPENING_HOURS, MENU and JOBS.

Production tolerates legacy shapes from scrapers activated before the format
existed (a warning, so no repair storm); the Doctor's publish gate sets
``strict_shapes`` so every newly published scraper emits the canonical form.
"""

import pytest

from spider_contract import (
    RecordExpectations,
    ScrapedRecord,
    shape_errors,
    validate_record,
)

SITE = "https://www.example.com"
TR = {"start": "11:30", "end": "14:00", "type": "OPEN"}
TEXTS = {"de": "", "fr": "", "en": "", "it": ""}

HOURS = {
    "regular_hours": {"MONDAY": [TR], "SUNDAY": []},
    "special_periods": [
        {"name": "Sommerpause", "from": "07-15", "to": "08-10", "hours": {"MONDAY": []}}
    ],
    "exceptions": [
        {"date": "2026-12-24", "hours": [{"start": "11:30", "end": "15:00", "type": "OPEN"}], "description": "Heiligabend"},
        {"date": "2026-12-25", "hours": [], "description": "Weihnachten"},
    ],
    "additional_texts": TEXTS,
    "provider_name": {"de": "operaitor", "fr": "", "en": "", "it": ""},
}

ITEM = {
    "name": "Zürcher Geschnetzeltes",
    "description": "mit Rösti",
    "prices": [{"amount": 38.5, "currency": "CHF", "label": None}],
    "tags": [],
}
MENU = {
    "current": [{"name": "Hauptgänge", "kind": "FOOD", "items": [ITEM]}],
    "week_plans": [
        {
            "name": "Mittagsmenü",
            "valid_from": "2026-12-07",
            "valid_to": "2026-12-11",
            "days": [{"day": "MONDAY", "date": "2026-12-07", "items": [ITEM]}],
        }
    ],
    "documents": [
        {
            "url": "https://www.example.com/wochenkarte.pdf",
            "title": "Wochenkarte",
            "kind": "WEEK_PLAN",
            "text": "Montag ...",
            "text_method": "OCR",
        }
    ],
}
JOBS = [
    {
        "title": "Koch/Köchin EFZ",
        "url": "https://jobs.dualoo.com/portal/abc/1",
        "workload": "80-100%",
        "location": "Zürich",
        "employment_type": "PERMANENT",
        "provider": "dualoo",
    }
]


def test_canonical_values_have_no_shape_errors() -> None:
    assert shape_errors("OPENING_HOURS", HOURS) == []
    assert shape_errors("MENU", MENU) == []
    assert shape_errors("JOBS", JOBS) == []


def test_menu_with_only_a_document_is_canonical() -> None:
    value = {"current": [], "week_plans": [], "documents": [MENU["documents"][0]]}
    assert shape_errors("MENU", value) == []


@pytest.mark.parametrize(
    ("name", "value", "fragment"),
    [
        ("OPENING_HOURS", {"Mon": "11:00 - 22:00"}, "regular_hours"),
        ("OPENING_HOURS", {**HOURS, "regular_hours": {"Montag": [TR]}}, "unknown day"),
        ("OPENING_HOURS", {**HOURS, "regular_hours": {"MONDAY": [{"start": "9:00", "end": "17:00", "type": "OPEN"}]}}, "HH:MM"),
        ("OPENING_HOURS", {**HOURS, "exceptions": [{"date": "24.12.2026", "hours": [], "description": ""}]}, "YYYY-MM-DD"),
        ("OPENING_HOURS", {**HOURS, "special_periods": [{"name": "x", "from": "2026-07-15", "to": "08-10", "hours": {}}]}, "MM-DD"),
        ("MENU", "Speisekarte als PDF", "object"),
        ("MENU", {"Weinkarte": "https://www.example.com/wein.pdf"}, "current"),
        ("MENU", {"current": [], "week_plans": [], "documents": []}, "empty"),
        ("MENU", {**MENU, "current": [{"name": "x", "kind": "WINE", "items": []}]}, "kind"),
        ("MENU", {**MENU, "current": [{"name": "x", "kind": "FOOD", "items": [{**ITEM, "prices": [{"amount": "38.50", "currency": "CHF"}]}]}]}, "amount"),
        ("MENU", {**MENU, "week_plans": [{**MENU["week_plans"][0], "days": [{"day": "Mo", "date": None, "items": []}]}]}, "unknown day"),
        ("MENU", {**MENU, "documents": [{"url": "menu.pdf", "kind": "MENU"}]}, "absolute"),
        ("JOBS", {"title": "Koch"}, "list"),
        ("JOBS", [], "empty"),
        ("JOBS", [{"url": "https://www.example.com/jobs/1"}], "title"),
    ],
)
def test_legacy_or_malformed_values_are_named(name: str, value: object, fragment: str) -> None:
    errors = shape_errors(name, value)
    assert errors, (name, value)
    assert any(fragment in error for error in errors), errors


def record(fields: dict) -> ScrapedRecord:
    return ScrapedRecord(entry_id="example", website=SITE, fields=fields)


LEGACY = {"MENU": {"value": "Speisekarte als PDF", "source": f"{SITE}/menu"}}


def test_production_tolerates_legacy_shapes_with_a_warning() -> None:
    result = validate_record(record(LEGACY), RecordExpectations(allowed_source_hosts=["www.example.com"]))
    assert result.valid, result.errors
    assert any(warning.startswith("field MENU shape:") for warning in result.warnings)


def test_strict_shapes_reject_legacy_values() -> None:
    result = validate_record(
        record(LEGACY),
        RecordExpectations(allowed_source_hosts=["www.example.com"], strict_shapes=True),
    )
    assert not result.valid
    assert any(error.startswith("field MENU shape:") for error in result.errors)
