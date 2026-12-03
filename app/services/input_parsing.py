"""Shared, strict parsers for Nigerian rental-search and listing inputs."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation


def parse_naira_amount(value: object) -> Decimal | None:
    if not isinstance(value, str):
        value = str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else ""
    cleaned = value.strip().replace(" ", "")
    cleaned = re.sub(r"\.$", "", cleaned)
    shorthand = re.fullmatch(r"(?:₦|#|NGN)?([\d,]+(?:\.\d{1,2})?)([km])", cleaned, flags=re.I)
    if shorthand:
        number = shorthand.group(1)
        multiplier = Decimal("1000") if shorthand.group(2).casefold() == "k" else Decimal("1000000")
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", number):
            return None
        try:
            amount = (Decimal(number.replace(",", "")) * multiplier).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return None
        return amount if amount.is_finite() and 0 < amount < Decimal("10000000000") else None
    if cleaned[:3].casefold() == "ngn":
        cleaned = cleaned[3:]
    if cleaned.startswith(("₦", "#")):
        cleaned = cleaned[1:]
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", cleaned):
        return None
    try:
        amount = Decimal(cleaned.replace(",", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and 0 < amount < Decimal("10000000000") else None


_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def parse_bedroom_count(value: str) -> int | None:
    text = value.strip().casefold()
    match = re.fullmatch(r"(\d+)(?:\s*(?:-\s*)?bed(?:room)?s?)?", text)
    if match:
        count = int(match.group(1))
        return count if 0 <= count <= 30 else None
    match = re.fullmatch(r"([a-z]+)(?:\s+bed(?:room)?s?)?", text)
    if match:
        count = _NUMBER_WORDS.get(match.group(1))
        return count if count is not None and 0 <= count <= 30 else None
    return None
