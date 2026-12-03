"""Upgrade the existing SQLite verification outcome constraint safely."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database


class VerificationResultMigrationTests(unittest.TestCase):
    def test_migration_preserves_rows_and_allows_unavailable(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "migration.sqlite"
            connection = sqlite3.connect(path)
            connection.executescript("""
                CREATE TABLE properties (property_id VARCHAR(36) PRIMARY KEY);
                INSERT INTO properties VALUES ('property-a');
                CREATE TABLE property_verification_checks (
                    check_id VARCHAR(36) NOT NULL PRIMARY KEY,
                    property_id VARCHAR(36) NOT NULL,
                    check_type VARCHAR NOT NULL,
                    check_result VARCHAR NOT NULL,
                    check_details TEXT,
                    checked_at DATETIME NOT NULL,
                    CONSTRAINT ck_verification_check_type CHECK (check_type IN ('Duplicate Image', 'Document OCR')),
                    CONSTRAINT ck_verification_check_result CHECK (check_result IN ('Possible Duplicate', 'No Duplicate', 'Text Extracted', 'No Readable Text')),
                    FOREIGN KEY(property_id) REFERENCES properties (property_id)
                );
                INSERT INTO property_verification_checks VALUES ('check-a','property-a','Duplicate Image','No Duplicate','old row','2026-01-01');
            """)
            connection.commit(); connection.close()
            with patch.object(database, "DATABASE_PATH", path):
                database._migrate_verification_unavailable_result()
            connection = sqlite3.connect(path)
            self.assertEqual(connection.execute("SELECT check_result,check_details FROM property_verification_checks WHERE check_id='check-a'").fetchone(), ("No Duplicate", "old row"))
            connection.execute("INSERT INTO property_verification_checks VALUES ('check-b','property-a','Duplicate Image','Unavailable','hash failed','2026-01-02')")
            connection.commit(); connection.close()


if __name__ == "__main__":
    unittest.main()
