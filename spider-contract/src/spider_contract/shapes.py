"""Canonical value shapes of the record's fields.

OPENING_HOURS matches localch-kafka's ``OpeningHours`` record
(ch.local.kafka.transport.component.entry): snake_case keys, uppercase
English days, 24h "HH:MM" ranges typed OPEN / CLOSED / BY_APPOINTMENT,
recurring special periods as "MM-DD", exceptions as "YYYY-MM-DD".

MENU separates what a guest can order now from dated week plans, and keeps
every menu document (PDF) with its extracted text::

    {"current":    [{"name", "kind": FOOD|DRINKS, "items": [item]}],
     "week_plans": [{"name", "valid_from", "valid_to",
                     "days": [{"day", "date", "items": [item]}]}],
     "documents":  [{"url", "title", "kind": MENU|WEEK_PLAN|DRINKS|OTHER,
                     "text", "text_method": TEXT_LAYER|OCR|None}]}

    item = {"name", "description", "prices": [{"amount", "currency", "label"}],
            "tags": [str]}

JOBS is a non-empty list of postings, each with at least a title::

    [{"title", "url", "workload", "location", "employment_type", "provider"}]

``shape_errors`` names every deviation; it never raises.
"""

from __future__ import annotations

import re
from typing import Any

DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
RANGE_TYPES = ("OPEN", "CLOSED", "BY_APPOINTMENT")
SECTION_KINDS = ("FOOD", "DRINKS")
DOCUMENT_KINDS = ("MENU", "WEEK_PLAN", "DRINKS", "OTHER")
TEXT_METHODS = ("TEXT_LAYER", "OCR")

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_MONTH_DAY = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_DATE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_ABSOLUTE_URL = re.compile(r"^https?://[^\s/]+")


def _str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _opt_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _ranges(where: str, ranges: Any, errors: list[str]) -> None:
    if not isinstance(ranges, list):
        errors.append(f"{where} must be a list of time ranges")
        return
    for index, entry in enumerate(ranges):
        at = f"{where}[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{at} must be an object")
            continue
        for key in ("start", "end"):
            if not isinstance(entry.get(key), str) or not _TIME.match(entry[key]):
                errors.append(f"{at}.{key} must be 24h HH:MM")
        if entry.get("type") not in RANGE_TYPES:
            errors.append(f"{at}.type must be one of {', '.join(RANGE_TYPES)}")


def _day_map(where: str, days: Any, errors: list[str]) -> None:
    if not isinstance(days, dict):
        errors.append(f"{where} must be an object keyed by day")
        return
    for day, ranges in days.items():
        if day not in DAYS:
            errors.append(f"{where} has unknown day {day!r}")
            continue
        _ranges(f"{where}.{day}", ranges, errors)


def opening_hours_errors(value: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(value, dict) or "regular_hours" not in value:
        return ["must be an object with regular_hours, special_periods, exceptions, additional_texts"]
    _day_map("regular_hours", value["regular_hours"], errors)
    periods = value.get("special_periods", [])
    if not isinstance(periods, list):
        errors.append("special_periods must be a list")
        periods = []
    for index, period in enumerate(periods):
        at = f"special_periods[{index}]"
        if not isinstance(period, dict):
            errors.append(f"{at} must be an object")
            continue
        if not _str(period.get("name")):
            errors.append(f"{at}.name is required")
        for key in ("from", "to"):
            if not isinstance(period.get(key), str) or not _MONTH_DAY.match(period[key]):
                errors.append(f"{at}.{key} must be MM-DD")
        _day_map(f"{at}.hours", period.get("hours"), errors)
    exceptions = value.get("exceptions", [])
    if not isinstance(exceptions, list):
        errors.append("exceptions must be a list")
        exceptions = []
    for index, exception in enumerate(exceptions):
        at = f"exceptions[{index}]"
        if not isinstance(exception, dict):
            errors.append(f"{at} must be an object")
            continue
        if not isinstance(exception.get("date"), str) or not _DATE.match(exception["date"]):
            errors.append(f"{at}.date must be YYYY-MM-DD")
        _ranges(f"{at}.hours", exception.get("hours"), errors)
        if not _opt_str(exception.get("description")):
            errors.append(f"{at}.description must be text")
    texts = value.get("additional_texts", {})
    if not isinstance(texts, dict) or not all(isinstance(text, str) for text in texts.values()):
        errors.append("additional_texts must map languages to text")
    return errors


def _items(where: str, items: Any, errors: list[str]) -> None:
    if not isinstance(items, list):
        errors.append(f"{where} must be a list of items")
        return
    for index, item in enumerate(items):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{at} must be an object")
            continue
        if not _str(item.get("name")):
            errors.append(f"{at}.name is required")
        if not _opt_str(item.get("description")):
            errors.append(f"{at}.description must be text")
        prices = item.get("prices", [])
        if not isinstance(prices, list):
            errors.append(f"{at}.prices must be a list")
            prices = []
        for p_index, price in enumerate(prices):
            p_at = f"{at}.prices[{p_index}]"
            if not isinstance(price, dict):
                errors.append(f"{p_at} must be an object")
                continue
            amount = price.get("amount")
            if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0:
                errors.append(f"{p_at}.amount must be a non-negative number")
            if not (isinstance(price.get("currency"), str) and re.fullmatch(r"[A-Z]{3}", price["currency"])):
                errors.append(f"{p_at}.currency must be an ISO code such as CHF")
            if not _opt_str(price.get("label")):
                errors.append(f"{p_at}.label must be text")
        tags = item.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            errors.append(f"{at}.tags must be a list of text")


def menu_errors(value: Any) -> list[str]:
    if not isinstance(value, dict) or not {"current", "week_plans", "documents"} & set(value):
        return ["must be an object with current, week_plans and documents"]
    errors: list[str] = []
    current = value.get("current", [])
    plans = value.get("week_plans", [])
    documents = value.get("documents", [])
    for key, part in (("current", current), ("week_plans", plans), ("documents", documents)):
        if not isinstance(part, list):
            errors.append(f"{key} must be a list")
    if errors:
        return errors
    if not (current or plans or documents):
        return ["menu is empty: no current sections, week plans or documents (use null)"]
    for index, section in enumerate(current):
        at = f"current[{index}]"
        if not isinstance(section, dict):
            errors.append(f"{at} must be an object")
            continue
        if not _str(section.get("name")):
            errors.append(f"{at}.name is required")
        if section.get("kind") not in SECTION_KINDS:
            errors.append(f"{at}.kind must be one of {', '.join(SECTION_KINDS)}")
        _items(f"{at}.items", section.get("items"), errors)
    for index, plan in enumerate(plans):
        at = f"week_plans[{index}]"
        if not isinstance(plan, dict):
            errors.append(f"{at} must be an object")
            continue
        if not _str(plan.get("name")):
            errors.append(f"{at}.name is required")
        for key in ("valid_from", "valid_to"):
            if plan.get(key) is not None and not (isinstance(plan[key], str) and _DATE.match(plan[key])):
                errors.append(f"{at}.{key} must be YYYY-MM-DD or null")
        days = plan.get("days")
        if not isinstance(days, list) or not days:
            errors.append(f"{at}.days must be a non-empty list")
            continue
        for d_index, day in enumerate(days):
            d_at = f"{at}.days[{d_index}]"
            if not isinstance(day, dict):
                errors.append(f"{d_at} must be an object")
                continue
            if day.get("day") not in DAYS:
                errors.append(f"{d_at} has unknown day {day.get('day')!r}")
            if day.get("date") is not None and not (isinstance(day["date"], str) and _DATE.match(day["date"])):
                errors.append(f"{d_at}.date must be YYYY-MM-DD or null")
            _items(f"{d_at}.items", day.get("items"), errors)
    for index, document in enumerate(documents):
        at = f"documents[{index}]"
        if not isinstance(document, dict):
            errors.append(f"{at} must be an object")
            continue
        if not (isinstance(document.get("url"), str) and _ABSOLUTE_URL.match(document["url"])):
            errors.append(f"{at}.url must be an absolute http(s) URL")
        if document.get("kind") not in DOCUMENT_KINDS:
            errors.append(f"{at}.kind must be one of {', '.join(DOCUMENT_KINDS)}")
        if not _opt_str(document.get("text")):
            errors.append(f"{at}.text must be text or null")
        method = document.get("text_method")
        if method is not None and method not in TEXT_METHODS:
            errors.append(f"{at}.text_method must be one of {', '.join(TEXT_METHODS)} or null")
        if (document.get("text") is None) != (method is None):
            errors.append(f"{at}.text and text_method must be set together")
    return errors


def jobs_errors(value: Any) -> list[str]:
    if not isinstance(value, list):
        return ["must be a list of postings"]
    if not value:
        return ["jobs list is empty (use null)"]
    errors: list[str] = []
    for index, posting in enumerate(value):
        at = f"[{index}]"
        if not isinstance(posting, dict):
            errors.append(f"{at} must be an object")
            continue
        if not _str(posting.get("title")):
            errors.append(f"{at}.title is required")
        url = posting.get("url")
        if url is not None and not (isinstance(url, str) and _ABSOLUTE_URL.match(url)):
            errors.append(f"{at}.url must be an absolute http(s) URL or null")
        for key in ("workload", "location", "employment_type", "provider"):
            if not _opt_str(posting.get(key)):
                errors.append(f"{at}.{key} must be text or null")
    return errors


_CHECKS = {"OPENING_HOURS": opening_hours_errors, "MENU": menu_errors, "JOBS": jobs_errors}


def shape_errors(name: str, value: Any) -> list[str]:
    """Deviations of a non-null field value from its canonical shape."""
    check = _CHECKS.get(name)
    return check(value) if check else []
