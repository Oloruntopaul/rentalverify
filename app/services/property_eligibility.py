"""Shared backend rule for properties visible to renters."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Property


DEMONSTRATION_PROPERTY_CODES = frozenset(
    f"PROP-{number:04d}" for number in range(1, 7)
)


def renter_eligibility_criteria():
    """Return the complete SQL condition for a renter-visible property."""
    return (
        Property.status == "Approved",
        Property.availability_status == "Available",
        Property.data_review_status == "Ready for Listing",
        Property.record_classification == "Genuine",
    )


def is_renter_eligible(db: Session, property_id: str) -> bool:
    """Check current database values, bypassing potentially stale ORM objects."""
    return db.scalar(
        select(Property.property_id)
        .where(Property.property_id == property_id, *renter_eligibility_criteria())
        .limit(1)
    ) is not None


def renter_visibility_reasons(property_record: Property) -> list[str]:
    """Return every reason a property is not currently visible to renters."""
    reasons: list[str] = []
    if property_record.status != "Approved":
        reasons.append(
            "Rejected" if property_record.status == "Rejected" else "Verification Required"
        )
    if property_record.availability_status != "Available":
        reasons.append("Unavailable")
    if property_record.data_review_status != "Ready for Listing":
        reasons.append("Data Review Required")
    if property_record.record_classification != "Genuine":
        reasons.append("Classification Required")
    return reasons
