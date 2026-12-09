"""Jobs and menus hosted off the official domain.

Job portals (JobCloud, dualoo, Personio, ...) and document hosts (CDNs,
Google Drive, menu apps) serve content the business publishes through its own
website. Such a value is accepted when the field names, in ``via``, the page on
the verified site that links to or embeds it. Every other field still needs a
source on the verified site.
"""

from spider_contract import RecordExpectations, ScrapedRecord, validate_record

SITE = "https://www.example.com"
RULES = RecordExpectations(allowed_source_hosts=["www.example.com"])


def record(fields: dict) -> ScrapedRecord:
    return ScrapedRecord(entry_id="example", website=SITE, fields=fields)


JOBS = [{"title": "Koch/Köchin 100%"}]


def test_offsite_jobs_are_accepted_when_linked_from_the_official_site() -> None:
    result = validate_record(
        record(
            {
                "JOBS": {
                    "value": JOBS,
                    "source": "https://jobs.dualoo.com/portal/abc",
                    "via": f"{SITE}/jobs",
                }
            }
        ),
        RULES,
    )
    assert result.valid, result.errors


def test_offsite_menu_document_is_accepted_when_linked_from_the_official_site() -> None:
    result = validate_record(
        record(
            {
                "MENU": {
                    "value": {"current": [], "week_plans": [], "documents": [{"url": "x"}]},
                    "source": "https://cdn.prod.website-files.com/abc/menu.pdf",
                    "via": f"{SITE}/menu",
                }
            }
        ),
        RULES,
    )
    assert result.valid, result.errors


def test_offsite_source_without_via_is_rejected() -> None:
    result = validate_record(
        record({"JOBS": {"value": JOBS, "source": "https://jobs.dualoo.com/portal/abc"}}),
        RULES,
    )
    assert not result.valid
    assert any("jobs.dualoo.com is not allowed" in error for error in result.errors)


def test_via_must_itself_be_on_the_verified_site() -> None:
    result = validate_record(
        record(
            {
                "JOBS": {
                    "value": JOBS,
                    "source": "https://jobs.dualoo.com/portal/abc",
                    "via": "https://www.local.ch/de/d/zuerich/example",
                }
            }
        ),
        RULES,
    )
    assert not result.valid
    assert any("via host www.local.ch is not allowed" in error for error in result.errors)


def test_opening_hours_cannot_come_from_offsite_even_with_via() -> None:
    result = validate_record(
        record(
            {
                "OPENING_HOURS": {
                    "value": {"regular_hours": {}},
                    "source": "https://www.google.com/maps/place/example",
                    "via": f"{SITE}/kontakt",
                }
            }
        ),
        RULES,
    )
    assert not result.valid
    assert any("OPENING_HOURS source host www.google.com" in error for error in result.errors)


def test_null_field_must_not_carry_via() -> None:
    result = validate_record(
        record({"JOBS": {"value": None, "source": None, "via": f"{SITE}/jobs"}}),
        RULES,
    )
    assert not result.valid
    assert "field JOBS is null but has provenance" in result.errors
