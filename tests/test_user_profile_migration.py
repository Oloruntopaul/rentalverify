"""Temporary-SQLite tests for the user profile fields migration."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.migrate_user_profile_fields import MigrationError, migrate_database


LEGACY_SCHEMA = (
    """
    CREATE TABLE users (
        user_id VARCHAR(36) PRIMARY KEY NOT NULL,
        full_name VARCHAR NOT NULL,
        phone_number VARCHAR NOT NULL UNIQUE,
        email VARCHAR,
        user_role VARCHAR NOT NULL,
        created_at DATETIME NOT NULL,
        password_hash VARCHAR,
        CONSTRAINT ck_users_role CHECK (
            user_role IN ('Tenant', 'Landlord', 'Agent', 'Administrator')
        )
    )
    """,
    """
    CREATE TABLE properties (
        property_id VARCHAR(36) PRIMARY KEY NOT NULL,
        property_code VARCHAR NOT NULL UNIQUE,
        submitter_id VARCHAR(36) NOT NULL REFERENCES users(user_id),
        address TEXT NOT NULL,
        location VARCHAR NOT NULL,
        rent_amount NUMERIC(12, 2) NOT NULL,
        rent_period VARCHAR NOT NULL,
        property_type VARCHAR NOT NULL,
        bedrooms INTEGER NOT NULL,
        facilities TEXT,
        description TEXT,
        status VARCHAR NOT NULL DEFAULT 'Pending',
        availability_status VARCHAR NOT NULL DEFAULT 'Unavailable',
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        ai_verification_summary TEXT,
        CONSTRAINT ck_properties_status CHECK (
            status IN ('Pending', 'Approved', 'Rejected', 'More Information Required')
        ),
        CONSTRAINT ck_properties_availability CHECK (
            availability_status IN ('Available', 'Unavailable')
        )
    )
    """,
    """
    CREATE TABLE property_images (
        image_id VARCHAR(36) PRIMARY KEY NOT NULL,
        property_id VARCHAR(36) NOT NULL REFERENCES properties(property_id),
        image_url TEXT NOT NULL,
        created_at DATETIME NOT NULL,
        perceptual_hash VARCHAR
    )
    """,
    """
    CREATE TABLE supporting_documents (
        document_id VARCHAR(36) PRIMARY KEY NOT NULL,
        property_id VARCHAR(36) NOT NULL REFERENCES properties(property_id),
        document_type VARCHAR NOT NULL,
        document_url TEXT NOT NULL,
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE property_reviews (
        review_id VARCHAR(36) PRIMARY KEY NOT NULL,
        property_id VARCHAR(36) NOT NULL REFERENCES properties(property_id),
        administrator_id VARCHAR(36) NOT NULL REFERENCES users(user_id),
        decision VARCHAR NOT NULL,
        review_comment TEXT,
        reviewed_at DATETIME NOT NULL,
        CONSTRAINT ck_property_reviews_decision CHECK (
            decision IN ('Approved', 'Rejected', 'More Information Required')
        )
    )
    """,
    """
    CREATE TABLE property_verification_checks (
        check_id VARCHAR(36) PRIMARY KEY NOT NULL,
        property_id VARCHAR(36) NOT NULL REFERENCES properties(property_id),
        check_type VARCHAR NOT NULL,
        check_result VARCHAR NOT NULL,
        check_details TEXT,
        checked_at DATETIME NOT NULL,
        CONSTRAINT ck_verification_check_type CHECK (
            check_type IN ('Duplicate Image', 'Document OCR')
        ),
        CONSTRAINT ck_verification_check_result CHECK (
            check_result IN ('Possible Duplicate', 'No Duplicate', 'Text Extracted', 'No Readable Text')
        )
    )
    """,
    """
    CREATE TABLE tenant_requests (
        request_id VARCHAR(36) PRIMARY KEY NOT NULL,
        tenant_id VARCHAR(36) NOT NULL REFERENCES users(user_id),
        original_message TEXT NOT NULL,
        location VARCHAR NOT NULL,
        maximum_budget NUMERIC(12, 2) NOT NULL,
        property_type VARCHAR,
        bedrooms INTEGER,
        facilities TEXT,
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE conversation_sessions (
        session_id VARCHAR(36) PRIMARY KEY NOT NULL,
        user_id VARCHAR(36) NOT NULL REFERENCES users(user_id),
        process_type VARCHAR NOT NULL,
        current_step VARCHAR NOT NULL,
        collected_data TEXT NOT NULL DEFAULT '{}',
        updated_at DATETIME NOT NULL,
        CONSTRAINT ck_conversation_process_type CHECK (
            process_type IN ('Property submission', 'Tenant request')
        )
    )
    """,
)

LEGACY_USER_COLUMNS = (
    "user_id",
    "full_name",
    "phone_number",
    "email",
    "user_role",
    "created_at",
    "password_hash",
)


def create_legacy_database(path: Path) -> None:
    """Create a temporary database with the existing eight-table schema."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        for statement in LEGACY_SCHEMA:
            connection.execute(statement)
        connection.executemany(
            "INSERT INTO users "
            "(user_id, full_name, phone_number, email, user_role, created_at, password_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ("user-admin", "Test Admin", "+2340000000001", "admin@example.test", "Administrator", "2026-01-01", "hash"),
                ("user-landlord", "Test Landlord", "+2340000000002", None, "Landlord", "2026-01-02", None),
                ("user-tenant", "Test Tenant", "+2340000000003", "tenant@example.test", "Tenant", "2026-01-03", None),
            ),
        )
        connection.execute(
            "INSERT INTO properties "
            "(property_id, property_code, submitter_id, address, location, rent_amount, "
            "rent_period, property_type, bedrooms, status, availability_status, created_at, updated_at) "
            "VALUES ('property-1', 'PROP-TEST-1', 'user-landlord', '1 Test Road', 'Bodija', "
            "100000, 'Yearly', 'Flat', 2, 'Pending', 'Unavailable', '2026-01-04', '2026-01-04')"
        )
        connection.execute(
            "INSERT INTO property_images (image_id, property_id, image_url, created_at) "
            "VALUES ('image-1', 'property-1', 'fixture/photo.jpg', '2026-01-04')"
        )
        connection.execute(
            "INSERT INTO supporting_documents "
            "(document_id, property_id, document_type, document_url, created_at) "
            "VALUES ('document-1', 'property-1', 'Utility bill', 'fixture/bill.pdf', '2026-01-04')"
        )
        connection.execute(
            "INSERT INTO property_reviews "
            "(review_id, property_id, administrator_id, decision, reviewed_at) "
            "VALUES ('review-1', 'property-1', 'user-admin', 'Rejected', '2026-01-05')"
        )
        connection.execute(
            "INSERT INTO property_verification_checks "
            "(check_id, property_id, check_type, check_result, checked_at) "
            "VALUES ('check-1', 'property-1', 'Duplicate Image', 'No Duplicate', '2026-01-04')"
        )
        connection.execute(
            "INSERT INTO tenant_requests "
            "(request_id, tenant_id, original_message, location, maximum_budget, created_at) "
            "VALUES ('request-1', 'user-tenant', 'Need a flat', 'Bodija', 200000, '2026-01-06')"
        )
        connection.execute(
            "INSERT INTO conversation_sessions "
            "(session_id, user_id, process_type, current_step, updated_at) "
            "VALUES ('session-1', 'user-landlord', 'Property submission', 'photos', '2026-01-06')"
        )
        connection.commit()
    finally:
        connection.close()


def snapshot_database(path: Path) -> tuple[tuple[str, ...], dict[str, tuple[tuple, ...]]]:
    connection = sqlite3.connect(path)
    try:
        tables = tuple(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        )
        rows: dict[str, tuple[tuple, ...]] = {}
        for table in tables:
            if table == "users":
                columns = ", ".join(f'"{column}"' for column in LEGACY_USER_COLUMNS)
            else:
                columns = "*"
            rows[table] = tuple(
                tuple(record)
                for record in connection.execute(f'SELECT {columns} FROM "{table}" ORDER BY 1')
            )
        return tables, rows
    finally:
        connection.close()


class UserProfileMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-migration-test-", ignore_cleanup_errors=True)
        self.database_path = Path(self.temp_dir.name) / "legacy-test.sqlite"
        create_legacy_database(self.database_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_adds_three_columns_and_preserves_tables_rows_and_links(self) -> None:
        before_tables, before_rows = snapshot_database(self.database_path)
        with sqlite3.connect(self.database_path) as connection:
            before_foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(before_foreign_keys, [])

        added = migrate_database(self.database_path)

        self.assertEqual(added, 3)
        after_tables, after_rows = snapshot_database(self.database_path)
        self.assertEqual(after_tables, before_tables)
        self.assertEqual(after_rows, before_rows)
        with sqlite3.connect(self.database_path) as connection:
            columns = {
                row[1]: row for row in connection.execute('PRAGMA table_info("users")')
            }
            self.assertEqual(columns["profile_picture_path"][2].upper(), "VARCHAR")
            self.assertEqual(columns["profile_picture_path"][3], 0)
            self.assertEqual(columns["whatsapp_notifications_consent"][2].upper(), "BOOLEAN")
            self.assertEqual(columns["whatsapp_notifications_consent"][3], 1)
            self.assertEqual(columns["whatsapp_notifications_consent"][4], "0")
            self.assertEqual(columns["whatsapp_consent_at"][2].upper(), "DATETIME")
            self.assertEqual(columns["whatsapp_consent_at"][3], 0)
            user_defaults = connection.execute(
                "SELECT profile_picture_path, whatsapp_notifications_consent, whatsapp_consent_at "
                "FROM users ORDER BY user_id"
            ).fetchall()
            self.assertEqual(user_defaults, [(None, 0, None)] * 3)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_second_run_is_a_no_op(self) -> None:
        self.assertEqual(migrate_database(self.database_path), 3)
        before_tables, before_rows = snapshot_database(self.database_path)

        self.assertEqual(migrate_database(self.database_path), 0)

        after_tables, after_rows = snapshot_database(self.database_path)
        self.assertEqual(after_tables, before_tables)
        self.assertEqual(after_rows, before_rows)

    def test_missing_database_is_not_created(self) -> None:
        missing_path = Path(self.temp_dir.name) / "missing.sqlite"

        with self.assertRaises(MigrationError):
            migrate_database(missing_path)

        self.assertFalse(missing_path.exists())

    def test_incompatible_existing_column_aborts_without_partial_changes(self) -> None:
        with sqlite3.connect(self.database_path) as connection:
            connection.execute(
                "ALTER TABLE users ADD COLUMN profile_picture_path INTEGER NOT NULL DEFAULT 7"
            )
        before_tables, before_rows = snapshot_database(self.database_path)

        with self.assertRaises(MigrationError):
            migrate_database(self.database_path)

        after_tables, after_rows = snapshot_database(self.database_path)
        self.assertEqual(after_tables, before_tables)
        self.assertEqual(after_rows, before_rows)
        with sqlite3.connect(self.database_path) as connection:
            columns = {
                row[1] for row in connection.execute('PRAGMA table_info("users")')
            }
        self.assertNotIn("whatsapp_notifications_consent", columns)
        self.assertNotIn("whatsapp_consent_at", columns)


if __name__ == "__main__":
    unittest.main()
