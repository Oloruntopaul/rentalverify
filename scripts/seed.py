"""Create the administrator and six repeatable demonstration properties."""

from __future__ import annotations

import hashlib
import os
import secrets
from decimal import Decimal
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
from sqlalchemy import or_, select

from app.database import PROJECT_ROOT, SessionLocal, init_db
from app.models import (
    Property,
    PropertyImage,
    PropertyReview,
    PropertyVerificationCheck,
    SupportingDocument,
    User,
)


# Synthetic sample data only; this is not a real WhatsApp contact.
ADMIN_PHONE = "+2340000000000"
DEMO_PROPERTIES = [
    ("PROP-0001", "Pending", "Unavailable"),
    ("PROP-0002", "Approved", "Available"),
    ("PROP-0003", "Approved", "Unavailable"),
    ("PROP-0004", "Rejected", "Unavailable"),
    ("PROP-0005", "More Information Required", "Unavailable"),
    ("PROP-0006", "Approved", "Available"),
]


def hash_password(password: str) -> str:
    """Hash a password with scrypt using a unique random salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def make_demo_property(code: str, status: str, availability: str, admin: User, index: int) -> Property:
    return Property(
        property_code=code,
        submitter_id=admin.user_id,
        address=f"{index} Sample Road",
        location="Ibadan, Oyo State, Nigeria",
        rent_amount=Decimal("500000") + (index * Decimal("50000")),
        rent_period="Yearly",
        property_type="Flat",
        bedrooms=2 if index % 2 else 1,
        facilities="Water, Electricity",
        description=f"Sample property {code} for Stage 1 database demonstration.",
        status=status,
        availability_status=availability,
        ai_verification_summary="Stage 1 sample record; no AI checks have been run.",
    )


def seed() -> None:
    load_dotenv(PROJECT_ROOT / ".env")
    email = os.getenv("ADMIN_EMAIL", "").strip()
    password = os.getenv("ADMIN_PASSWORD", "")
    if not email or not password:
        raise SystemExit("Set ADMIN_EMAIL and ADMIN_PASSWORD in the local .env file before running the seed script.")

    init_db()
    with SessionLocal.begin() as session:
        admin_by_email = session.scalar(
            select(User).where(User.email == email, User.user_role == "Administrator")
        )
        other_admin = session.scalar(
            select(User).where(
                User.user_role == "Administrator",
                or_(User.email != email, User.email.is_(None)),
            )
        )
        if admin_by_email is None and other_admin is not None:
            raise SystemExit(
                "An Administrator account already exists with a different email. "
                "Update ADMIN_EMAIL in the local .env to that account's email; "
                "no additional administrator was created."
            )

        phone_owner = session.scalar(select(User).where(User.phone_number == ADMIN_PHONE))
        if phone_owner is not None and (admin_by_email is None or phone_owner.user_id != admin_by_email.user_id):
            raise SystemExit(
                "The synthetic administrator sample phone number is already used by another user. "
                "Resolve the existing user conflict before seeding; no user details were changed."
            )

        admin = admin_by_email
        if admin is None:
            admin = User(
                full_name="Project Administrator",
                phone_number=ADMIN_PHONE,
                email=email,
                user_role="Administrator",
                password_hash=hash_password(password),
            )
            session.add(admin)
            session.flush()
        elif admin.password_hash is None:
            admin.password_hash = hash_password(password)

        for index, (code, status, availability) in enumerate(DEMO_PROPERTIES, start=1):
            prop = session.scalar(select(Property).where(Property.property_code == code))
            if prop is None:
                prop = make_demo_property(code, status, availability, admin, index)
                session.add(prop)
                session.flush()
                session.add_all(
                    [
                        PropertyImage(image_url=f"sample/property_images/{code.lower()}-1.jpg", property_id=prop.property_id, perceptual_hash=f"samplehash{index:02d}"),
                        SupportingDocument(document_type="Utility bill", document_url=f"sample/documents/{code.lower()}-utility.pdf", property_id=prop.property_id),
                    ]
                )
                if status != "Pending":
                    session.add(
                        PropertyReview(
                            property_id=prop.property_id,
                            administrator_id=admin.user_id,
                            decision=status if status in {"Approved", "Rejected"} else "More Information Required",
                            review_comment="Sample review record for Stage 1 demonstration.",
                        )
                    )
                if code == "PROP-0002":
                    session.add(
                        PropertyVerificationCheck(
                            property_id=prop.property_id,
                            check_type="Duplicate Image",
                            check_result="No Duplicate",
                            check_details="Sample seed record; no image comparison was run.",
                        )
                    )

    print("Seed complete: administrator and sample property records are ready.")


if __name__ == "__main__":
    seed()
