"""Legacy SQLite migration tests for property data-review safeguards."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database


class PropertyDataReviewMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-data-review-migration-")
        self.path = Path(self.temp_dir.name) / "legacy.sqlite"
        self._create_legacy_database()
        self.path_patch = patch.object(database, "DATABASE_PATH", self.path)
        self.path_patch.start()

    def tearDown(self) -> None:
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def _create_legacy_database(self) -> None:
        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(
            """
            CREATE TABLE users (user_id TEXT PRIMARY KEY);
            CREATE TABLE properties (
                property_id TEXT PRIMARY KEY,
                property_code TEXT NOT NULL UNIQUE,
                submitter_id TEXT NOT NULL REFERENCES users(user_id),
                address TEXT NOT NULL,
                location TEXT NOT NULL,
                rent_amount NUMERIC NOT NULL,
                rent_period TEXT NOT NULL,
                property_type TEXT NOT NULL,
                bedrooms INTEGER NOT NULL,
                facilities TEXT,
                description TEXT,
                status TEXT NOT NULL,
                availability_status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                ai_verification_summary TEXT
            );
            CREATE TABLE property_reviews (
                review_id TEXT PRIMARY KEY,
                property_id TEXT NOT NULL REFERENCES properties(property_id),
                administrator_id TEXT NOT NULL REFERENCES users(user_id),
                decision TEXT NOT NULL,
                review_comment TEXT,
                reviewed_at TEXT NOT NULL
            );
            CREATE TABLE property_verification_checks (
                check_id TEXT PRIMARY KEY,
                property_id TEXT NOT NULL REFERENCES properties(property_id),
                check_type TEXT NOT NULL,
                check_result TEXT NOT NULL,
                check_details TEXT,
                checked_at TEXT NOT NULL
            );
            CREATE TABLE property_images (
                image_id TEXT PRIMARY KEY,
                property_id TEXT NOT NULL REFERENCES properties(property_id),
                image_url TEXT NOT NULL,
                created_at TEXT NOT NULL,
                perceptual_hash TEXT
            );
            CREATE TABLE supporting_documents (
                document_id TEXT PRIMARY KEY,
                property_id TEXT NOT NULL REFERENCES properties(property_id),
                document_type TEXT NOT NULL,
                document_url TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE property_interests (
                interest_id TEXT PRIMARY KEY,
                property_id TEXT NOT NULL REFERENCES properties(property_id),
                renter_user_id TEXT REFERENCES users(user_id),
                renter_whatsapp_number TEXT NOT NULL,
                contact_user_id TEXT REFERENCES users(user_id),
                status TEXT NOT NULL,
                contact_requested BOOLEAN NOT NULL,
                notification_status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO users (user_id) VALUES ('admin-1'), ('landlord-1'), ('renter-1');
            """
        )
        statuses = [
            "Rejected", "Approved", "Approved", "Rejected", "More Information Required",
            "Approved", "Approved", "Rejected", "Approved", "More Information Required",
            "Approved", "Approved", "Approved", "Rejected", "Approved",
        ]
        availabilities = [
            "Unavailable", "Available", "Unavailable", "Unavailable", "Unavailable",
            "Available", "Available", "Unavailable", "Available", "Unavailable",
            "Available", "Available", "Available", "Unavailable", "Available",
        ]
        for number, (status, availability) in enumerate(zip(statuses, availabilities), start=1):
            connection.execute(
                """INSERT INTO properties (
                    property_id, property_code, submitter_id, address, location,
                    rent_amount, rent_period, property_type, bedrooms, facilities,
                    description, status, availability_status, created_at, updated_at,
                    ai_verification_summary
                ) VALUES (?, ?, 'landlord-1', ?, 'Ibadan', 700000, 'Yearly', 'Flat', 2,
                          'Water', 'Existing description', ?, ?, '2026-01-01',
                          '2026-01-02', 'Existing summary')""",
                (
                    f"property-id-{number}",
                    f"PROP-{number:04d}",
                    f"{number} Existing Road",
                    status,
                    availability,
                ),
            )
        connection.execute(
            "INSERT INTO property_reviews VALUES ('review-1', 'property-id-1', 'admin-1', 'Rejected', 'kept', '2026-01-03')"
        )
        connection.execute(
            "INSERT INTO property_verification_checks VALUES ('check-1', 'property-id-1', 'Duplicate Image', 'No Duplicate', 'kept', '2026-01-03')"
        )
        connection.execute(
            "INSERT INTO property_images VALUES ('image-1', 'property-id-1', 'uploads/properties/kept.jpg', '2026-01-03', 'hash')"
        )
        connection.execute(
            "INSERT INTO supporting_documents VALUES ('document-1', 'property-id-1', 'Utility bill', 'uploads/documents/kept.pdf', '2026-01-03')"
        )
        connection.execute(
            "INSERT INTO property_interests VALUES ('interest-1', 'property-id-1', 'renter-1', '+234800000001', 'landlord-1', 'Pending', 1, 'Sent', '2026-01-03', '2026-01-03')"
        )
        connection.commit()
        connection.close()

    def test_initial_mapping_preserves_existing_property_data_and_relationships(self) -> None:
        before = sqlite3.connect(self.path)
        original_properties = before.execute(
            "SELECT property_id, property_code, address, description, status, availability_status, created_at, updated_at FROM properties ORDER BY property_code"
        ).fetchall()
        before_counts = {
            table: before.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in (
                "property_reviews", "property_verification_checks", "property_images",
                "supporting_documents", "property_interests",
            )
        }
        before_relationships = {
            table: before.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in (
                "property_reviews", "property_verification_checks", "property_images",
                "supporting_documents", "property_interests",
            )
        }
        before.close()

        database._migrate_property_data_review()

        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA foreign_keys=ON")
        rows = connection.execute(
            "SELECT property_id, property_code, address, description, status, availability_status, created_at, updated_at, data_review_status, record_classification FROM properties ORDER BY property_code"
        ).fetchall()
        self.assertEqual(len(rows), 15)
        self.assertEqual([row[:8] for row in rows], original_properties)
        self.assertTrue(all(row[8] == "Needs Data Review" for row in rows))
        self.assertEqual(
            [row[9] for row in rows],
            ["Demonstration"] * 6 + ["Unconfirmed"] * 9,
        )
        self.assertEqual(
            {
                table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in before_counts
            },
            before_counts,
        )
        self.assertEqual(
            {
                table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in before_relationships
            },
            before_relationships,
        )
        self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(
            connection.execute("SELECT count(*) FROM property_data_review_history").fetchone()[0],
            0,
        )
        connection.close()

    def test_migration_is_repeatable_and_does_not_reset_admin_changes(self) -> None:
        database._migrate_property_data_review()
        connection = sqlite3.connect(self.path)
        connection.execute(
            "UPDATE properties SET data_review_status='Ready for Listing', record_classification='Genuine' WHERE property_code='PROP-0007'"
        )
        connection.commit()
        connection.close()

        database._migrate_property_data_review()

        connection = sqlite3.connect(self.path)
        state = connection.execute(
            "SELECT data_review_status, record_classification FROM properties WHERE property_code='PROP-0007'"
        ).fetchone()
        self.assertEqual(state, ("Ready for Listing", "Genuine"))
        self.assertEqual(
            connection.execute("SELECT count(*) FROM property_data_review_history").fetchone()[0],
            0,
        )
        connection.close()


if __name__ == "__main__":
    unittest.main()
