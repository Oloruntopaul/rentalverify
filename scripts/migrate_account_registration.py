
"""Add dedicated WhatsApp account registration and document tables."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / "rental.db"
BACKUP_DIR = ROOT / "backups"


def main() -> int:
    if not DATABASE.is_file():
        print(f"STOP: Database not found: {DATABASE}")
        return 1

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"rental_before_registration_{timestamp}.db"

    source = sqlite3.connect(DATABASE)
    backup = sqlite3.connect(backup_path)

    try:
        source.backup(backup)
    finally:
        backup.close()

    print(f"Backup created: {backup_path}")

    connection = sqlite3.connect(DATABASE)
    connection.execute("PRAGMA foreign_keys = ON")

    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        required = {"users", "account_reviews", "whatsapp_identities"}
        missing = required - tables

        if missing:
            raise RuntimeError(
                f"Required existing tables are missing: {sorted(missing)}"
            )

        connection.execute("BEGIN IMMEDIATE")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS account_registration_sessions (
                session_id VARCHAR(36) PRIMARY KEY NOT NULL,
                phone_number VARCHAR NOT NULL UNIQUE,
                whatsapp_chat_id VARCHAR,
                current_step VARCHAR NOT NULL,
                collected_data TEXT NOT NULL DEFAULT '{}',
                updated_at DATETIME NOT NULL
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS account_documents (
                document_id VARCHAR(36) PRIMARY KEY NOT NULL,
                user_id VARCHAR(36) NOT NULL,
                document_type VARCHAR NOT NULL,
                file_path TEXT NOT NULL,
                original_filename VARCHAR,
                mime_type VARCHAR NOT NULL,
                review_status VARCHAR NOT NULL DEFAULT 'Pending',
                uploaded_at DATETIME NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                CHECK (
                    document_type IN (
                        'Identity Document',
                        'Ownership Proof',
                        'Agent Mandate',
                        'Other'
                    )
                ),
                CHECK (
                    review_status IN (
                        'Pending',
                        'Accepted',
                        'Rejected'
                    )
                )
            )
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS
            ix_account_documents_user_id
            ON account_documents(user_id)
        """)

        connection.commit()

        integrity = connection.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]

        foreign_key_issues = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if integrity != "ok" or foreign_key_issues:
            raise RuntimeError(
                f"Database validation failed: {integrity}; "
                f"foreign-key issues: {foreign_key_issues}"
            )

        print("SUCCESS: Registration tables are ready.")
        print("Created: account_registration_sessions")
        print("Created: account_documents")
        print(f"Database integrity: {integrity}")
        return 0

    except Exception as error:
        connection.rollback()
        print(f"MIGRATION FAILED: {error}", file=sys.stderr)
        print("The original database transaction was rolled back.")
        print(f"Backup retained at: {backup_path}")
        return 1

    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
