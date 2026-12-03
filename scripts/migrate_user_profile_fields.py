"""Safely add the approved profile and WhatsApp-consent columns to users.

The migration is deliberately separate from application startup. Example:

    python -m scripts.migrate_user_profile_fields --database C:/path/to/existing.sqlite

The project rental.db is always protected and cannot be migrated by this
script.
"""
from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DATABASE_PATH = PROJECT_ROOT / "rental.db"


class MigrationError(RuntimeError):
    """Raised when the target database is unsafe or cannot be migrated."""


@dataclass(frozen=True)
class ColumnDefinition:
    name: str
    sqlite_type: str
    not_null: bool
    default: str | None
    add_sql: str


APPROVED_COLUMNS = (
    ColumnDefinition(
        name="profile_picture_path",
        sqlite_type="VARCHAR",
        not_null=False,
        default=None,
        add_sql='ALTER TABLE "users" ADD COLUMN "profile_picture_path" VARCHAR DEFAULT NULL',
    ),
    ColumnDefinition(
        name="whatsapp_notifications_consent",
        sqlite_type="BOOLEAN",
        not_null=True,
        default="0",
        add_sql=(
            'ALTER TABLE "users" ADD COLUMN '
            '"whatsapp_notifications_consent" BOOLEAN NOT NULL DEFAULT 0'
        ),
    ),
    ColumnDefinition(
        name="whatsapp_consent_at",
        sqlite_type="DATETIME",
        not_null=False,
        default=None,
        add_sql='ALTER TABLE "users" ADD COLUMN "whatsapp_consent_at" DATETIME DEFAULT NULL',
    ),
)


def _normalize_default(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    while normalized.startswith("(") and normalized.endswith(")"):
        normalized = normalized[1:-1].strip()
    normalized = normalized.strip("'\" ").upper()
    return None if normalized == "NULL" else normalized


def _read_user_columns(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = connection.execute('PRAGMA table_info("users")').fetchall()
    if not rows:
        raise MigrationError('The target database does not contain a "users" table.')
    return {str(row[1]): row for row in rows}


def _validate_existing_column(
    definition: ColumnDefinition, row: sqlite3.Row
) -> None:
    actual_type = str(row[2]).upper()
    actual_not_null = bool(row[3])
    actual_default = _normalize_default(row[4])
    if (
        actual_type != definition.sqlite_type
        or actual_not_null != definition.not_null
        or actual_default != definition.default
    ):
        raise MigrationError(
            f'Column "{definition.name}" already exists with a different definition. '
            "No migration changes were committed."
        )


def _table_names(connection: sqlite3.Connection) -> tuple[str, ...]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return tuple(str(row[0]) for row in rows)


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _table_row_counts(
    connection: sqlite3.Connection, table_names: Sequence[str]
) -> dict[str, int]:
    return {
        table_name: int(
            connection.execute(
                f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"
            ).fetchone()[0]
        )
        for table_name in table_names
    }


def _open_existing_database(database_path: Path) -> tuple[Path, sqlite3.Connection]:
    try:
        resolved_path = database_path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise MigrationError(
            f"Database file does not exist or cannot be resolved: {database_path}"
        ) from exc
    if not resolved_path.is_file():
        raise MigrationError(f"Database path is not a file: {resolved_path}")

    # mode=rw is a second safeguard: SQLite will refuse to create a missing file.
    try:
        connection = sqlite3.connect(
            resolved_path.as_uri() + "?mode=rw",
            uri=True,
            timeout=10,
            isolation_level=None,
        )
    except sqlite3.Error as exc:
        raise MigrationError(f"Could not open the existing database: {exc}") from exc
    connection.row_factory = sqlite3.Row
    return resolved_path, connection


def migrate_database(
    database_path: Path,
) -> int:
    """Add missing approved columns; return the number of columns added.

    This function never creates a database file. It always refuses the
    project's live rental.db — there is no override flag.
    """
    resolved_path, connection = _open_existing_database(Path(database_path))
    live_path = LIVE_DATABASE_PATH.resolve()
    if resolved_path == live_path:
        connection.close()
        raise MigrationError(
            "The project rental.db is protected. This migration script must "
            "not be run against the live database."
        )

    try:
        connection.execute("BEGIN IMMEDIATE")
        original_tables = _table_names(connection)
        if "users" not in original_tables:
            raise MigrationError('The target database does not contain a "users" table.')
        original_counts = _table_row_counts(connection, original_tables)
        original_foreign_key_issues = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

        user_columns = _read_user_columns(connection)
        for definition in APPROVED_COLUMNS:
            existing = user_columns.get(definition.name)
            if existing is not None:
                _validate_existing_column(definition, existing)

        added = 0
        for definition in APPROVED_COLUMNS:
            if definition.name not in user_columns:
                connection.execute(definition.add_sql)
                added += 1

        final_columns = _read_user_columns(connection)
        for definition in APPROVED_COLUMNS:
            _validate_existing_column(definition, final_columns[definition.name])

        if _table_names(connection) != original_tables:
            raise MigrationError("The table list changed unexpectedly; migration cancelled.")
        if _table_row_counts(connection, original_tables) != original_counts:
            raise MigrationError("A table's record count changed; migration cancelled.")
        final_foreign_key_issues = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()
        if final_foreign_key_issues != original_foreign_key_issues:
            raise MigrationError(
                "Foreign-key results changed unexpectedly; migration cancelled."
            )

        connection.execute("COMMIT")
        return added
    except sqlite3.Error as exc:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise MigrationError(
            f"SQLite could not complete the migration: {exc}"
        ) from exc
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Add the three approved profile and consent columns to users."
    )
    parser.add_argument(
        "--database",
        required=True,
        type=Path,
        help="Path to an existing SQLite database file; no default database is used.",
    )
    args = parser.parse_args(argv)

    try:
        added = migrate_database(args.database)
    except MigrationError as exc:
        parser.exit(status=2, message=f"Migration stopped: {exc}\n")

    if added:
        print(f"Migration complete: added {added} column(s) to users.")
    else:
        print("No changes needed: all approved users columns already exist.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
