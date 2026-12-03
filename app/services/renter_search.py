"""Gemini interpretation for renter searches; matching remains SQLAlchemy-only."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.property_verification import GEMINI_API_ROOT
from app.services.input_parsing import parse_naira_amount
from app.models import Property
from app.services.property_eligibility import renter_eligibility_criteria


@dataclass(frozen=True)
class SearchPreferences:
    locations: list[str]
    maximum_budget: Decimal | None
    rent_period: str | None
    property_type: str | None
    bedrooms: int | None
    facilities: list[str]
    clarification: str | None = None
    budget_mode: str = "unspecified"
    quality_preference: str | None = None


BUDGET_MODES = {"maximum", "flexible", "unspecified"}
FLEXIBLE_BUDGET_PATTERNS = (
    r"\b(?:budget|price range)\s+(?:is\s+)?(?:open|flexible)\b",
    r"\b(?:flexible|open)\s+(?:budget|price range)\b",
    r"\bno\s+(?:fixed\s+)?budget\s+limit\b",
    r"\b(?:any|no)\s+budget\b",
    r"\b(?:money|price|budget)\s+(?:is\s+)?(?:not|isn't|isnt|doesn't|doesnt)\s+(?:really\s+)?(?:an?\s+)?issue\b",
    r"\b(?:money|price)\s+is\s+no\s+object\b",
    r"\bbudget\s+doesn't\s+matter\b|\bbudget\s+doesnt\s+matter\b",
)
EXPLICIT_BUDGET_PATTERN = re.compile(
    r"(?:\b(?:budget|spend|pay|afford|maximum|max|under|below|up\s+to|"
    r"not\s+more\s+than|not\s+exceed|less\s+than|within)\b[^\d₦]{0,24}"
    r"(?:₦|ngn\s*)?\d|(?:₦|ngn\s*)\d)",
    re.IGNORECASE,
)
QUALITY_WORDS = {
    "beautiful", "clean", "comfortable", "good", "lovely", "luxury",
    "nice", "quality", "safe", "spacious", "well-maintained",
}


def parse_budget(value: object) -> Decimal | None:
    return parse_naira_amount(value)


def is_flexible_budget_request(message: str) -> bool:
    text = (message or "").casefold()
    if text.strip(" .!?,\t") in {
        "open", "flexible", "no limit", "any amount", "no maximum", "no max"
    }:
        return True
    return (
        any(re.search(pattern, text) for pattern in FLEXIBLE_BUDGET_PATTERNS)
        and not EXPLICIT_BUDGET_PATTERN.search(text)
    )


def available_property_areas(db: Session) -> list[tuple[str, int]]:
    """Return current locations and counts for Approved, Available listings."""
    locations = db.scalars(
        select(Property.location).where(
            *renter_eligibility_criteria(),
        )
    ).all()
    grouped: dict[str, list[object]] = {}
    for value in locations:
        location = (value or "").strip()
        if not location:
            continue
        key = location.casefold()
        if key not in grouped:
            grouped[key] = [location, 0]
        grouped[key][1] = int(grouped[key][1]) + 1
    return sorted(
        ((str(value[0]), int(value[1])) for value in grouped.values()),
        key=lambda item: item[0].casefold(),
    )


def interpret_search(message: str) -> SearchPreferences | None:
    """Return validated structured preferences or None when Gemini is unavailable."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = (os.getenv("GEMINI_OCR_MODEL", "").strip() or os.getenv("GEMINI_MODEL", "").strip()).removeprefix("models/")
    if not api_key or not model or len(message) > 1000:
        return None
    prompt = (
        "Interpret the renter's message using ordinary, informal English, including spelling variations, greetings mixed "
        "with requests, and incomplete requests. Extract only preferences explicitly stated. Understand Nigerian English "
        "such as 'I am looking an apartment in bodija and my budget is 700k'. Convert shorthand such as 700k to 700000 "
        "naira and preserve its magnitude. Capture every requested area, including areas joined by 'or'. Infer bedrooms "
        "from forms such as 'two-bedroom' or '2 beds'. Do not guess missing values. Return ONLY JSON with keys: "
        "intent ('property_search' or 'other'), locations (array of strings), maximum_budget (number or null), "
        "budget_mode ('maximum', 'flexible', or 'unspecified'), rent_period (Yearly, Monthly, Weekly, Daily or null), "
        "property_type (string or null), bedrooms (integer or null), facilities (array of verified requested features), "
        "quality_preference (short subjective preference or null), clarification ('property_type', 'location', 'budget', "
        "or null). Mark 'budget is open', 'money is not an issue', and equivalent wording as flexible with no maximum. "
        "A missing budget is unspecified, not zero and not flexible. Put words such as 'nice', 'somewhere good', or "
        "'somewhere comfortable' only in quality_preference; never convert them into facilities or claims about a property. "
        "A greeting alone is intent 'other'. Do not propose properties, invent locations, or decide whether a property is "
        "genuine or eligible. If the location is unclear, use []. If property type is unclear but required, set clarification "
        "to 'property_type'.\nMessage: " + json.dumps(message[:1000], ensure_ascii=False)
    )
    try:
        response = requests.post(
            f"{GEMINI_API_ROOT}/{model}:generateContent",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0, "maxOutputTokens": 512}},
            timeout=(5, 30),
        )
        response.raise_for_status()
        parts = response.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw = next((p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")), "")
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
        value = json.loads(raw)
        if not isinstance(value, dict):
            return None
        intent = value.get("intent")
        if isinstance(intent, str) and intent.casefold() not in {
            "property_search", "search", "rental_search"
        }:
            return None
        locations = _string_list(value.get("locations"), 5, 80)
        facilities = _string_list(value.get("facilities"), 12, 80)
        facilities = [
            facility for facility in facilities
            if not (set(facility.casefold().split()) & QUALITY_WORDS)
        ]
        budget = parse_budget(value.get("maximum_budget")) if value.get("maximum_budget") is not None else None
        budget_mode = value.get("budget_mode")
        budget_mode = budget_mode.casefold() if isinstance(budget_mode, str) else ""
        if is_flexible_budget_request(message):
            budget = None
            budget_mode = "flexible"
        elif budget_mode not in BUDGET_MODES:
            budget_mode = "maximum" if budget is not None else "unspecified"
        elif budget_mode == "flexible":
            budget = None
        elif budget is not None:
            budget_mode = "maximum"
        else:
            budget_mode = "unspecified"
        period = value.get("rent_period")
        period_map = {"yearly": "Yearly", "annual": "Yearly", "annually": "Yearly", "monthly": "Monthly", "weekly": "Weekly", "daily": "Daily"}
        period = period_map.get(period.casefold()) if isinstance(period, str) else None
        clarification = value.get("clarification")
        if clarification not in (None, "property_type", "location", "budget"):
            clarification = None
        prop_type = value.get("property_type")
        supported_types = {"flat", "apartment", "house", "duplex", "bungalow", "self contain", "self-contained", "studio", "room", "terrace", "terraced house", "detached house", "semi-detached house"}
        if prop_type is not None and (
            not isinstance(prop_type, str)
            or len(prop_type.strip()) > 60
            or prop_type.strip().casefold() not in supported_types
        ):
            prop_type = None
            clarification = "property_type"
        bedrooms = value.get("bedrooms")
        if bedrooms is not None and (isinstance(bedrooms, bool) or not isinstance(bedrooms, int) or not 0 <= bedrooms <= 30):
            return None
        quality = value.get("quality_preference")
        if not isinstance(quality, str) or len(quality.strip()) > 120:
            quality = None
        else:
            quality = quality.strip() or None
        return SearchPreferences(
            locations,
            budget,
            period,
            prop_type.strip() if prop_type else None,
            bedrooms,
            facilities,
            clarification,
            budget_mode,
            quality,
        )
    except Exception:
        return None


def _string_list(value: object, maximum: int, item_length: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value[:maximum] if isinstance(item, str) and item.strip() and len(item.strip()) <= item_length]
