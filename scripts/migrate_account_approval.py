
"""Safely migrate RentalVerify accounts to an approval workflow.

Default behaviour: test against a database copy or backup.
Use --allow-live explicitly before migrating the live database.
"""

import argparse
import sqlite3
import uuid
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DATABASE = (PROJECT_ROOT / "rental.db").resolve()

VALID_ROLES = {"Administrator", "Landlord", "Agent", "Tenant"}


def migrate(database_path: Path) -> None:
    database_path = database_path.resolve()

    if not database_path.exists():
        raise FileNotFoundError(f"Database not found: {database_path}")

    conn = sqlite3.connect(database_path)
    conn.execute("PRAGMA foreign_keys = ON")

    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"Database integrity check failed: {integrity}")

        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(users)")
        }

        if not columns:
            raise RuntimeError("The users table was not found.")

        if "account_status" in columns or "phone_verified_at" in columns:
            raise RuntimeError(
                "Account approval columns already exist. "
                "Migration stopped to avoid unintended changes."
            )

        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        if "account_reviews" in existing_tables:
            raise RuntimeError("account_reviews already exists.")

        if "whatsapp_identities" in existing_tables:
            raise RuntimeError("whatsapp_identities already exists.")

        users = conn.execute(
            "SELECT user_id, user_role FROM users"
        ).fetchall()

        invalid_roles = [
            (user_id, role)
            for user_id, role in users
            if role not in VALID_ROLES
        ]

        if invalid_roles:
            raise RuntimeError(f"Unexpected user roles found: {invalid_roles}")

        administrator_count = sum(
            1 for _, role in users if role == "Administrator"
        )

        if administrator_count == 0:
            raise RuntimeError(
                "No Administrator account found. Migration stopped."
            )

        print(f"Database: {database_path}")
        print(f"Existing users: {len(users)}")
        print(f"Administrators to preserve: {administrator_count}")

        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            ALTER TABLE users
            ADD COLUMN account_status TEXT NOT NULL
            DEFAULT 'Pending'
            CHECK (account_status IN ('Pending', 'Approved', 'Rejected'))
        """)

        conn.execute("""
            ALTER TABLE users
            ADD COLUMN phone_verified_at DATETIME
        """)

        conn.execute("""
            UPDATE users
            SET account_status = CASE
                WHEN user_role = 'Administrator' THEN 'Approved'
                ELSE 'Pending'
            END
        """)

        conn.execute("""
            CREATE TABLE account_reviews (
                review_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                admin_user_id TEXT,
                event_type TEXT NOT NULL
                    CHECK (
                        event_type IN (
                            'ApplicationSubmitted',
                            'Approved',
                            'Rejected'
                        )
                    ),
                comments TEXT,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (user_id)
                    REFERENCES users(user_id),

                FOREIGN KEY (admin_user_id)
                    REFERENCES users(user_id)
            )
        """)

        conn.execute("""
            CREATE INDEX ix_account_reviews_user_id
            ON account_reviews(user_id)
        """)

        conn.execute("""
            CREATE TABLE whatsapp_identities (
                identity_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                identity_type TEXT NOT NULL
                    CHECK (identity_type IN ('lid', 'phone')),
                identity_value TEXT NOT NULL,
                verified_at DATETIME,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (user_id)
                    REFERENCES users(user_id)
                    ON DELETE CASCADE,

                UNIQUE(identity_type, identity_value),
                UNIQUE(user_id, identity_type)
            )
        """)

        conn.execute("""
            CREATE INDEX ix_whatsapp_identities_user_id
            ON whatsapp_identities(user_id)
        """)

        foreign_key_errors = conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if foreign_key_errors:
            raise RuntimeError(
                f"Foreign key check failed: {foreign_key_errors}"
            )

        final_integrity = conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]

        if final_integrity != "ok":
            raise RuntimeError(
                f"Final integrity check failed: {final_integrity}"
            )

        final_users = conn.execute("""
            SELECT user_role, account_status, COUNT(*)
            FROM users
            GROUP BY user_role, account_status
        """).fetchall()

        print("\nAccount status after migration:")
        for row in final_users:
            print(row)

        print("\nNew tables:")
        print("account_reviews")
        print("whatsapp_identities")

        conn.commit()
        print("\nMigration completed successfully.")

    except Exception:
        conn.rollback()
        print("\nMigration failed. All changes were rolled back.")
        raise

    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--database",
        required=True,
        help="Explicit path to the SQLite database to migrate.",
    )
    parser.add_argument(
        "--allow-live",
        action="store_true",
        help="Explicitly permit migration of rental.db.",
    )

    args = parser.parse_args()
    database_path = Path(args.database).resolve()

    if database_path == LIVE_DATABASE and not args.allow_live:
        raise SystemExit(
            "Live database migration blocked. "
            "Use --allow-live only after testing the backup."
        )

    if database_path != LIVE_DATABASE and args.allow_live:
        raise SystemExit(
            "--allow-live is only valid for the project's rental.db."
        )

    migrate(database_path)


if __name__ == "__main__":
    main()
