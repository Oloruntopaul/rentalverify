"""SQLite engine, session factory, and declarative base."""

import os
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "rental.db"))).resolve()
DATABASE_URL = f"sqlite:///{DATABASE_PATH.as_posix()}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def enable_sqlite_foreign_keys(connection, _record) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db() -> None:
    """Create the approved tables if they do not already exist."""
    from app import models  # noqa: F401  Register model metadata before create_all.

    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _migrate_property_data_review()
    _migrate_administrator_accounts()
    _migrate_verification_unavailable_result()


def _migrate_property_data_review() -> None:
    """Add safe listing-review fields without rebuilding existing tables."""
    if not DATABASE_PATH.is_file():
        return
    connection = sqlite3.connect(DATABASE_PATH)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(properties)")
        }
        if not columns:
            connection.commit()
            return

        classification_added = "record_classification" not in columns
        if "data_review_status" not in columns:
            connection.execute(
                """ALTER TABLE properties ADD COLUMN data_review_status VARCHAR
                   NOT NULL DEFAULT 'Needs Data Review'
                   CHECK (data_review_status IN ('Needs Data Review', 'Ready for Listing'))"""
            )
        if classification_added:
            connection.execute(
                """ALTER TABLE properties ADD COLUMN record_classification VARCHAR
                   NOT NULL DEFAULT 'Unconfirmed'
                   CHECK (record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration'))"""
            )
            demonstration_codes = tuple(
                f"PROP-{number:04d}" for number in range(1, 7)
            )
            placeholders = ", ".join("?" for _ in demonstration_codes)
            connection.execute(
                f"UPDATE properties SET record_classification='Demonstration' "
                f"WHERE property_code IN ({placeholders})",
                demonstration_codes,
            )

        connection.execute(
            """CREATE TABLE IF NOT EXISTS property_data_review_history (
                history_id VARCHAR(36) NOT NULL PRIMARY KEY,
                property_id VARCHAR(36) NOT NULL,
                previous_data_review_status VARCHAR NOT NULL,
                new_data_review_status VARCHAR NOT NULL,
                previous_record_classification VARCHAR NOT NULL,
                new_record_classification VARCHAR NOT NULL,
                administrator_id VARCHAR(36) NOT NULL,
                changed_at DATETIME NOT NULL,
                reason TEXT NOT NULL,
                CONSTRAINT ck_property_data_review_history_previous_status
                    CHECK (previous_data_review_status IN ('Needs Data Review', 'Ready for Listing')),
                CONSTRAINT ck_property_data_review_history_new_status
                    CHECK (new_data_review_status IN ('Needs Data Review', 'Ready for Listing')),
                CONSTRAINT ck_property_data_review_history_previous_classification
                    CHECK (previous_record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration')),
                CONSTRAINT ck_property_data_review_history_new_classification
                    CHECK (new_record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration')),
                CONSTRAINT ck_property_data_review_history_reason
                    CHECK (length(trim(reason)) > 0),
                FOREIGN KEY(property_id) REFERENCES properties (property_id) ON DELETE RESTRICT,
                FOREIGN KEY(administrator_id) REFERENCES users (user_id) ON DELETE RESTRICT
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_properties_data_review_status "
            "ON properties (data_review_status)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_properties_record_classification "
            "ON properties (record_classification)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_property_data_review_history_property_id "
            "ON property_data_review_history (property_id)"
        )
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise RuntimeError(
                "Property data-review migration found invalid database relationships."
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _migrate_administrator_accounts() -> None:
    """Add active-account support and protect administrator email uniqueness."""
    if not DATABASE_PATH.is_file():
        return
    connection = sqlite3.connect(DATABASE_PATH)
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(users)")
        }
        if not columns:
            return

        duplicates = connection.execute(
            """SELECT lower(trim(email)), count(*)
               FROM users
               WHERE user_role = 'Administrator'
                 AND email IS NOT NULL AND trim(email) <> ''
               GROUP BY lower(trim(email))
               HAVING count(*) > 1
               LIMIT 1"""
        ).fetchone()
        if duplicates:
            raise RuntimeError(
                "Administrator email addresses must be unique before the "
                "admin-management update can be enabled. Resolve the duplicate "
                "administrator email in the existing database and restart."
            )

        if "is_active" not in columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"
            )
        connection.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS uq_users_admin_email_normalized
               ON users (lower(trim(email)))
               WHERE user_role = 'Administrator'
                 AND email IS NOT NULL AND trim(email) <> ''"""
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _migrate_verification_unavailable_result() -> None:
    """Extend the existing SQLite result constraint without losing check rows."""
    if not DATABASE_PATH.is_file():
        return
    connection = sqlite3.connect(DATABASE_PATH)
    try:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='property_verification_checks'"
        ).fetchone()
        if not row or "'Unavailable'" in (row[0] or ""):
            return
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE property_verification_checks_new (
                check_id VARCHAR(36) NOT NULL PRIMARY KEY,
                property_id VARCHAR(36) NOT NULL,
                check_type VARCHAR NOT NULL,
                check_result VARCHAR NOT NULL,
                check_details TEXT,
                checked_at DATETIME NOT NULL,
                CONSTRAINT ck_verification_check_type CHECK (check_type IN ('Duplicate Image', 'Document OCR')),
                CONSTRAINT ck_verification_check_result CHECK (check_result IN ('Possible Duplicate', 'No Duplicate', 'Text Extracted', 'No Readable Text', 'Unavailable')),
                FOREIGN KEY(property_id) REFERENCES properties (property_id)
            )"""
        )
        connection.execute(
            "INSERT INTO property_verification_checks_new SELECT check_id, property_id, check_type, check_result, check_details, checked_at FROM property_verification_checks"
        )
        connection.execute("DROP TABLE property_verification_checks")
        connection.execute("ALTER TABLE property_verification_checks_new RENAME TO property_verification_checks")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
