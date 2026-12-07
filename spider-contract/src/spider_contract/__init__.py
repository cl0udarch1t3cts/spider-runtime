"""Record schema and validation rules shared by spider-executor and spider-doctor.

One implementation, so a scraper the Doctor publishes is judged by the same
rules the Executor enforces in production.
"""

from spider_contract.activation import (
    entry_contract_from_doctor_result,
    expectations_after_activation,
)
from spider_contract.records import (
    EntryId,
    ScrapedField,
    ScrapedRecord,
    ValidationResult,
)
from spider_contract.validation import (
    RecordExpectations,
    effective_expectations,
    validate_record,
)

__all__ = [
    "EntryId",
    "RecordExpectations",
    "ScrapedField",
    "ScrapedRecord",
    "ValidationResult",
    "effective_expectations",
    "entry_contract_from_doctor_result",
    "expectations_after_activation",
    "validate_record",
]
