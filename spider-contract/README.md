# spider-contract

Record schema and validation rules shared by `spider-executor` and
`spider-doctor`. Both services depend on this package, so a scraper the Doctor
publishes is judged by exactly the rules the Executor enforces in production.

| Module | Contents |
|---|---|
| `records` | `ScrapedRecord`, `ScrapedField`, `ValidationResult`, `EntryId` |
| `validation` | `RecordExpectations`, `validate_record()` (the Executor's acceptance check), `effective_expectations()` (an entry's stored rules plus the website-host fallback) |
| `activation` | `entry_contract_from_doctor_result()` (how the Executor turns a Doctor result into an entry's website and rules), `expectations_after_activation()` (what production will enforce once a result is activated) |

## How each side uses it

- **Executor**: the worker validates every run with `validate_record()` against
  `effective_expectations()`; activation of a Doctor commit applies
  `entry_contract_from_doctor_result()`.
- **Doctor**: the publish gate (`spider_doctor/verifier.py`) refuses a candidate
  unless its live record passes `validate_record()` against
  `expectations_after_activation()`, in addition to the Doctor's own stricter
  publish rules.

`spider-executor/tests/test_doctor_handoff.py` asserts that the Doctor's
prediction equals what the Executor enforces after a real handoff. Keep it
green when changing activation.

## Development

```bash
uv sync --frozen --dev
uv run pytest
uv run ruff check .
```

Both services reference this directory as a uv path dependency
(`[tool.uv.sources]`). After changing its dependencies, run `uv lock` in
`spider-contract`, `spider-executor` and `spider-doctor`. Docker builds receive
it as the named build context `spider-contract` (`additional_contexts` in each
compose file, `--build-context` in CI).
