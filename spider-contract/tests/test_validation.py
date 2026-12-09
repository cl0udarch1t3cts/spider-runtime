from spider_contract import RecordExpectations, ScrapedRecord, validate_record


def record(fields: dict) -> ScrapedRecord:
    return ScrapedRecord(entry_id="example", website="https://example.com", fields=fields)


def test_accepts_required_fields_with_provenance() -> None:
    result = validate_record(
        record({"OPENING_HOURS": {"value": "Example", "source": "https://example.com"}}),
        RecordExpectations(required_fields=["OPENING_HOURS"], minimum_non_null_fields=1),
    )
    assert result.valid
    assert result.errors == []


def test_rejects_missing_required_field() -> None:
    result = validate_record(
        record({"OPENING_HOURS": {"value": None, "source": None}}),
        RecordExpectations(required_fields=["OPENING_HOURS"]),
    )
    assert not result.valid
    assert "required field OPENING_HOURS is null" in result.errors


def test_rejects_value_without_provenance() -> None:
    result = validate_record(
        record({"OPENING_HOURS": {"value": "Example", "source": None}}),
        RecordExpectations(required_fields=["OPENING_HOURS"]),
    )
    assert not result.valid
    assert "field OPENING_HOURS has a value without provenance" in result.errors


def test_rejects_relative_or_non_http_provenance() -> None:
    result = validate_record(
        record({"OPENING_HOURS": {"value": "Example", "source": "generated"}}),
        RecordExpectations(required_fields=["OPENING_HOURS"]),
    )
    assert not result.valid
    assert "field OPENING_HOURS source must be an absolute HTTP(S) URL" in result.errors


def test_accepts_provenance_from_own_domain_variants() -> None:
    # www vs apex and subdomains of the verified site's own domain are the
    # same publisher; only foreign domains need explicit allowlisting.
    for source in (
        "https://www.example.com/menu",
        "https://example.com/menu",
        "https://jobs.example.com/openings",
    ):
        result = validate_record(
            record({"MENU": {"value": "Menu", "source": source}}),
            RecordExpectations(allowed_source_hosts=["www.example.com"]),
        )
        assert result.valid, (source, result.errors)


def test_still_rejects_lookalike_and_foreign_domains() -> None:
    for source in (
        "https://notexample.com/menu",
        "https://example.com.evil.ch/menu",
        "https://cdn.host.ch/menu.pdf",
    ):
        result = validate_record(
            record({"MENU": {"value": "Menu", "source": source}}),
            RecordExpectations(allowed_source_hosts=["example.com"]),
        )
        assert not result.valid, source


def test_accepts_undeclared_null_field_for_schema_growth() -> None:
    # The record schema can gain fields (e.g. JOBS) after an entry's contract
    # was activated; such fields arrive null and must not fail existing entries.
    result = validate_record(
        record(
            {
                "OPENING_HOURS": {"value": "Example", "source": "https://example.com"},
                "JOBS": {"value": None, "source": None},
            }
        ),
        RecordExpectations(required_fields=["OPENING_HOURS"]),
    )
    assert result.valid


def test_rejects_undeclared_null_field_with_provenance() -> None:
    result = validate_record(
        record(
            {
                "OPENING_HOURS": {"value": "Example", "source": "https://example.com"},
                "JOBS": {"value": None, "source": "https://example.com/jobs"},
            }
        ),
        RecordExpectations(required_fields=["OPENING_HOURS"]),
    )
    assert not result.valid
    assert "field JOBS is null but has provenance" in result.errors


def test_accepts_explicitly_allowed_null_field() -> None:
    result = validate_record(
        record(
            {
                "OPENING_HOURS": {"value": "Example", "source": "https://example.com"},
                "MENU": {"value": None, "source": None},
            }
        ),
        RecordExpectations(required_fields=["OPENING_HOURS"], allowed_null_fields=["MENU"]),
    )
    assert result.valid


def test_rejects_unexpected_provenance_domain() -> None:
    result = validate_record(
        record({"OPENING_HOURS": {"value": "Wrong", "source": "https://evil.example/page"}}),
        RecordExpectations(required_fields=["OPENING_HOURS"], allowed_source_hosts=["example.com"]),
    )
    assert not result.valid
    assert "field OPENING_HOURS source host evil.example is not allowed" in result.errors
