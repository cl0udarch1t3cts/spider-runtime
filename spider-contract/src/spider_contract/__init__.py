"""Record schema and validation rules shared by spider-executor and spider-doctor.

One implementation, so a scraper the Doctor publishes is judged by the same
rules the Executor enforces in production.
"""

from spider_contract.activation import (
    entry_contract_from_doctor_result,
    expectations_after_activation,
)
from spider_contract.records import (
    OFFSITE_FIELDS,
    RECORD_FIELDS,
    EntryId,
    ScrapedField,
    ScrapedRecord,
    ValidationResult,
    retain_record_fields,
)
from spider_contract.shapes import shape_errors
from spider_contract.validation import (
    RecordExpectations,
    effective_expectations,
    validate_record,
)

__all__ = [
    "OFFSITE_FIELDS",
    "RECORD_FIELDS",
    "EntryId",
    "RecordExpectations",
    "ScrapedField",
    "ScrapedRecord",
    "ValidationResult",
    "effective_expectations",
    "entry_contract_from_doctor_result",
    "expectations_after_activation",
    "retain_record_fields",
    "shape_errors",
    "validate_record",
]
