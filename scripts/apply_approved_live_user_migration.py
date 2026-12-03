"""One-time approved migration: add three user profile columns to rental.db.

This script was created for a single approved operation and is not reusable.
It hard-codes the exact database and backup paths. It must not be used for
any other database or any other migration.

Approval reference:
    Project owner approved the live migration on 2026-11-21.
    Backup verified:  C:\rental-verify\backups\rental_backup_20261121_143201.db
    Live database:    C:\rental-verify\rental.db

Usage:
    .\.venv\Scripts\python.exe scripts\apply_approved_live_user_migration.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


# ── Hard-coded paths (no CLI arguments accepted) ────────────────────────

LIVE_DB = Path(r"C:\rental-verify\rental.db")
BACKUP_DB = Path(r"C:\rental-verify\backups\rental_backup_20261121_143201.db")


# ── Approved ALTER TABLE statements ─────────────────────────────────────

APPROVED_ALTERATIONS = (
    'ALTER TABLE "users" ADD COLUMN "profile_picture_path" VARCHAR DEFAULT NULL',
    'ALTER TABLE "users" ADD COLUMN "whatsapp_notifications_consent" BOOLEAN NOT NULL DEFAULT 0',
    'ALTER TABLE "users" ADD COLUMN "whatsapp_consent_at" DATETIME DEFAULT NULL',
)

APPROVED_COLUMN_NAMES = (
    "profile_picture_path",
    "whatsapp_notifications_consent",
    "whatsapp_consent_at",
)


# ── Expected pre-migration state (from the read-only inspection) ────────

EXPECTED_TABLES = (
    "conversation_sessions",
    "properties",
    "property_images",
    "property_reviews",
    "property_verification_checks",
    "supporting_documents",
    "tenant_requests",
    "users",
)

EXPECTED_ROW_COUNTS = {
    "conversation_sessions": 0,
    "properties": 6,
    "property_images": 6,
    "property_reviews": 6,
    "property_verification_checks": 1,
    "supporting_documents": 6,
    "tenant_requests": 0,
    "users": 1,
}

EXPECTED_USER_COLUMNS_BEFORE = (
    "user_id",
    "full_name",
    "phone_number",
    "email",
    "user_role",
    "created_at",
    "password_hash",
)


# ── Helper functions ────────────────────────────────────────────────────

def abort(message: str) -> None:
    print(f"ABORTED: {message}", file=sys.stderr)
    sys.exit(1)


def get_table_names(conn: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    )


def get_row_counts(conn: sqlite3.Connection, tables: tuple[str, ...]) -> dict[str, int]:
    return {
        t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        for t in tables
    }


def get_column_names(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(
        row[1]
        for row in conn.execute(f'PRAGMA table_info("{table}")')
    )


def get_foreign_key_issues(conn: sqlite3.Connection) -> list:
    return conn.execute("PRAGMA foreign_key_check").fetchall()


# ── Phase 1: Pre-flight checks ─────────────────────────────────────────

def preflight() -> None:
    print("=" * 60)
    print("PHASE 1: PRE-FLIGHT CHECKS")
    print("=" * 60)

    # 1a. Confirm both files exist
    if not LIVE_DB.is_file():
        abort(f"Live database does not exist: {LIVE_DB}")
    print(f"[OK] Live database exists: {LIVE_DB} ({LIVE_DB.stat().st_size:,} bytes)")

    if not BACKUP_DB.is_file():
        abort(f"Backup database does not exist: {BACKUP_DB}")
    print(f"[OK] Backup exists: {BACKUP_DB} ({BACKUP_DB.stat().st_size:,} bytes)")

    # 1b. Verify backup integrity (read-only)
    print("\nVerifying backup...")
    backup_conn = sqlite3.connect(f"file:{BACKUP_DB}?mode=ro", uri=True)
    try:
        integrity = backup_conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            abort(f"Backup integrity check failed: {integrity}")
        print("[OK] Backup integrity_check: ok")

        backup_tables = get_table_names(backup_conn)
        if backup_tables != EXPECTED_TABLES:
            abort(f"Backup tables do not match. Got: {backup_tables}")
        print(f"[OK] Backup has {len(backup_tables)} expected tables")

        backup_counts = get_row_counts(backup_conn, backup_tables)
        if backup_counts != EXPECTED_ROW_COUNTS:
            abort(f"Backup row counts do not match. Got: {backup_counts}")
        print("[OK] Backup row counts match the inspected values")
    finally:
        backup_conn.close()

    # 1c. Verify live database pre-migration state (read-only)
    print("\nVerifying live database pre-migration state...")
    live_ro = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    try:
        live_tables = get_table_names(live_ro)
        if live_tables != EXPECTED_TABLES:
            abort(f"Live database tables do not match. Got: {live_tables}")
        print(f"[OK] Live database has {len(live_tables)} expected tables")

        live_counts = get_row_counts(live_ro, live_tables)
        if live_counts != EXPECTED_ROW_COUNTS:
            abort(f"Live database row counts do not match. Got: {live_counts}")
        print("[OK] Live database row counts match the inspected values")

        user_cols = get_column_names(live_ro, "users")
        if user_cols != EXPECTED_USER_COLUMNS_BEFORE:
            abort(f"Users table columns do not match expected pre-migration state. Got: {user_cols}")
        print(f"[OK] Users table has {len(user_cols)} columns (pre-migration)")

        # Confirm all three approved columns are missing
        for col in APPROVED_COLUMN_NAMES:
            if col in user_cols:
                abort(f"Column '{col}' already exists. Migration may have been applied already.")
        print("[OK] All three approved columns are confirmed MISSING")

        live_fk = get_foreign_key_issues(live_ro)
        if live_fk:
            abort(f"Live database has {len(live_fk)} foreign-key violation(s) before migration")
        print("[OK] No foreign-key violations before migration")
    finally:
        live_ro.close()

    print("\nAll pre-flight checks passed.")


# ── Phase 2: Migration ─────────────────────────────────────────────────

def migrate() -> None:
    print()
    print("=" * 60)
    print("PHASE 2: MIGRATION")
    print("=" * 60)

    conn = sqlite3.connect(
        f"file:{LIVE_DB.as_posix()}?mode=rw",
        uri=True,
        timeout=10,
        isolation_level=None,
    )
    try:
        # Record state before migration
        conn.execute("BEGIN IMMEDIATE")
        print("[TX] Transaction started")

        # ── In-transaction pre-migration checks ──
        tables_before = get_table_names(conn)
        if tables_before != EXPECTED_TABLES:
            conn.execute("ROLLBACK")
            abort(f"Table names do not match inside transaction. Got: {tables_before}")
        print("[TX OK] Table names match EXPECTED_TABLES")

        counts_before = get_row_counts(conn, tables_before)
        if counts_before != EXPECTED_ROW_COUNTS:
            conn.execute("ROLLBACK")
            abort(f"Row counts do not match inside transaction. Got: {counts_before}")
        print("[TX OK] Row counts match EXPECTED_ROW_COUNTS")

        user_cols_before = get_column_names(conn, "users")
        if user_cols_before != EXPECTED_USER_COLUMNS_BEFORE:
            conn.execute("ROLLBACK")
            abort(f"Users columns do not match inside transaction. Got: {user_cols_before}")
        print("[TX OK] Users columns match EXPECTED_USER_COLUMNS_BEFORE")

        for col in APPROVED_COLUMN_NAMES:
            if col in user_cols_before:
                conn.execute("ROLLBACK")
                abort(f"Column '{col}' already exists inside transaction.")
        print("[TX OK] All three approved columns confirmed MISSING")

        fk_before = get_foreign_key_issues(conn)
        if fk_before:
            conn.execute("ROLLBACK")
            abort(f"Foreign-key violations inside transaction: {len(fk_before)}")
        print("[TX OK] Zero foreign-key violations")

        print()

        # Apply the three ALTER TABLE statements
        for i, sql in enumerate(APPROVED_ALTERATIONS, 1):
            conn.execute(sql)
            print(f"[OK] Applied alteration {i}/3: {APPROVED_COLUMN_NAMES[i - 1]}")

        # ── Phase 3: Post-migration verification (inside transaction) ──

        print()
        print("=" * 60)
        print("PHASE 3: POST-MIGRATION VERIFICATION")
        print("=" * 60)

        # 3a. Confirm exactly three columns were added
        user_cols_after = get_column_names(conn, "users")
        expected_after = EXPECTED_USER_COLUMNS_BEFORE + APPROVED_COLUMN_NAMES
        if user_cols_after != expected_after:
            conn.execute("ROLLBACK")
            abort(f"Users columns after migration do not match expected. Got: {user_cols_after}")
        print(f"[OK] Users table now has {len(user_cols_after)} columns (7 original + 3 new)")

        # 3b. All eight tables still exist
        tables_after = get_table_names(conn)
        if tables_after != tables_before:
            conn.execute("ROLLBACK")
            abort(f"Table list changed. Before: {tables_before}, After: {tables_after}")
        print("[OK] All 8 tables still exist")

        # 3c. All original row counts unchanged
        counts_after = get_row_counts(conn, tables_after)
        if counts_after != counts_before:
            conn.execute("ROLLBACK")
            abort(f"Row counts changed. Before: {counts_before}, After: {counts_after}")
        print("[OK] All row counts unchanged")

        # 3d. Foreign-key check
        fk_after = get_foreign_key_issues(conn)
        if fk_after != fk_before:
            conn.execute("ROLLBACK")
            abort(f"Foreign-key check changed. Before: {len(fk_before)}, After: {len(fk_after)}")
        print(f"[OK] Foreign-key violations: {len(fk_after)} (unchanged)")

        # 3e. Existing users have correct defaults for new columns
        defaults = conn.execute(
            "SELECT profile_picture_path, whatsapp_notifications_consent, whatsapp_consent_at "
            "FROM users"
        ).fetchall()
        for row_index, row in enumerate(defaults):
            if row != (None, 0, None):
                conn.execute("ROLLBACK")
                abort(
                    f"User row {row_index} has unexpected defaults: {row}. "
                    f"Expected (None, 0, None)."
                )
        print(f"[OK] All {len(defaults)} existing user(s) have defaults: (NULL, 0, NULL)")

        # 3f. Integrity check
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            conn.execute("ROLLBACK")
            abort(f"Integrity check failed after migration: {integrity}")
        print("[OK] PRAGMA integrity_check: ok")

        # All checks passed — commit
        conn.execute("COMMIT")
        print("\n[COMMITTED] Transaction committed successfully.")

    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
            print("[ROLLBACK] Transaction rolled back due to SQLite error.", file=sys.stderr)
        abort(f"SQLite error: {exc}")
    except SystemExit:
        # Re-raise abort() calls (which use sys.exit)
        raise
    except Exception as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
            print("[ROLLBACK] Transaction rolled back due to unexpected error.", file=sys.stderr)
        abort(f"Unexpected error: {exc}")
    finally:
        conn.close()


# ── Main ────────────────────────────────────────────────────────────────

def main() -> int:
    print("One-time approved migration: add user profile columns to rental.db")
    print(f"Live database: {LIVE_DB}")
    print(f"Verified backup: {BACKUP_DB}")
    print()

    preflight()
    migrate()

    print()
    print("=" * 60)
    print("MIGRATION COMPLETE")
    print("=" * 60)
    print(f"Database: {LIVE_DB}")
    print(f"Columns added: {', '.join(APPROVED_COLUMN_NAMES)}")
    print(f"Backup remains at: {BACKUP_DB}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
