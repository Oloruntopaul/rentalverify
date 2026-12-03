"""Add 15 repeatable fictional Ibadan properties to an existing database.

Run from the project root after the original seed has created an Administrator:
    python -m scripts.seed_demo_data

For safe testing, pass a separate database file with --database.
"""

from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# code, status, availability, address, neighbourhood, type, bedrooms, rent, facilities
DEMO_PROPERTIES = (
    ("PROP-DEMO-IB-001", "Pending", "Unavailable", "12 Akinola Crescent", "Bodija", "Flat", 2, "1800000", "Water, electricity, parking"),
    ("PROP-DEMO-IB-002", "Pending", "Unavailable", "7 Alao Akala Street", "Akobo", "Duplex", 3, "2400000", "Water, fitted kitchen, parking"),
    ("PROP-DEMO-IB-003", "Pending", "Unavailable", "4 Ojo Akinyele Close", "Eleyele", "Mini flat", 1, "650000", "Water, prepaid meter"),
    ("PROP-DEMO-IB-004", "Pending", "Unavailable", "18 Fadeyi Avenue", "Challenge", "Flat", 2, "950000", "Water, security, parking"),
    ("PROP-DEMO-IB-005", "Pending", "Unavailable", "3 University Road", "Sango", "Self-contained", 1, "420000", "Water, prepaid meter"),
    ("PROP-DEMO-IB-006", "Approved", "Available", "21 Awolowo Avenue", "Bodija", "Flat", 2, "1600000", "Water, electricity, parking"),
    ("PROP-DEMO-IB-007", "Approved", "Available", "9 Fola Agoro Street", "Akobo", "Duplex", 3, "2800000", "Water, security, fitted kitchen"),
    ("PROP-DEMO-IB-008", "Approved", "Unavailable", "15 Oremeji Road", "Eleyele", "Flat", 2, "1050000", "Water, prepaid meter"),
    ("PROP-DEMO-IB-009", "Approved", "Available", "6 Oke-Ado Road", "Challenge", "Mini flat", 1, "720000", "Water, parking"),
    ("PROP-DEMO-IB-010", "Approved", "Unavailable", "2 Akinyele Layout", "Apete", "Bungalow", 3, "1900000", "Water, garden, parking"),
    ("PROP-DEMO-IB-011", "Rejected", "Unavailable", "5 New Ife Road", "Bodija", "Flat", 2, "1350000", "Water, electricity"),
    ("PROP-DEMO-IB-012", "Rejected", "Unavailable", "11 Awotan Road", "Apete", "Self-contained", 1, "380000", "Water, prepaid meter"),
    ("PROP-DEMO-IB-013", "More Information Required", "Unavailable", "8 Ashi Road", "Akobo", "Flat", 2, "1250000", "Water, parking"),
    ("PROP-DEMO-IB-014", "More Information Required", "Unavailable", "14 Sango Road", "Sango", "Mini flat", 1, "560000", "Water, security"),
    ("PROP-DEMO-IB-015", "More Information Required", "Unavailable", "10 Eleyele Market Road", "Eleyele", "Bungalow", 3, "1700000", "Water, electricity, parking"),
)


def seed(database_path: Path | None = None) -> int:
    """Insert missing demo rows only; return the number of new properties."""
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    if database_path is not None:
        os.environ["DATABASE_PATH"] = str(database_path.expanduser().resolve())

    # Import after the optional path is set because app.database reads it once.
    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import Property, User

    codes = [item[0] for item in DEMO_PROPERTIES]
    added = 0
    with SessionLocal.begin() as session:
        administrator = session.scalar(
            select(User)
            .where(User.user_role == "Administrator")
            .order_by(User.created_at.asc(), User.user_id.asc())
        )
        if administrator is None:
            raise SystemExit(
                "No Administrator account was found. Run the existing seed setup first; "
                "this script does not create or change users."
            )

        existing_codes = set(
            session.scalars(select(Property.property_code).where(Property.property_code.in_(codes))).all()
        )
        for code, status, availability, address, area, kind, bedrooms, rent, facilities in DEMO_PROPERTIES:
            if code in existing_codes:
                continue
            session.add(
                Property(
                    property_code=code,
                    submitter_id=administrator.user_id,
                    address=f"{address}, {area}, Ibadan, Oyo State",
                    location=f"{area}, Ibadan",
                    rent_amount=Decimal(rent),
                    rent_period="Yearly",
                    property_type=kind,
                    bedrooms=bedrooms,
                    facilities=facilities,
                    description=f"Fictional demonstration listing in {area}; not a real property or offer.",
                    status=status,
                    availability_status=availability,
                    data_review_status="Needs Data Review",
                    record_classification="Demonstration",
                    ai_verification_summary="Fictional demonstration record; no AI checks were run.",
                )
            )
            existing_codes.add(code)
            added += 1

    print(f"Demo seed complete: added {added} properties; existing demo records were kept.")
    return added


def main() -> None:
    parser = argparse.ArgumentParser(description="Add 15 fictional Ibadan properties to a database.")
    parser.add_argument(
        "--database",
        type=Path,
        help="Optional database file path; use this to test without touching rental.db.",
    )
    args = parser.parse_args()
    seed(args.database)


if __name__ == "__main__":
    main()
