"""Regression checks that app startup and test work avoid production files."""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import inspect

from app import database


def test_default_app_database_initializes_only_the_isolated_test_database(
    production_artifact_guard,
) -> None:
    test_database = Path(os.environ["RENTALVERIFY_TEST_DATABASE_PATH"]).resolve()
    production_database = Path(
        os.environ["RENTALVERIFY_PROTECTED_DATABASE_PATH"]
    ).resolve()

    assert database.DATABASE_PATH.resolve() == test_database
    assert test_database != production_database
    assert test_database.exists() is False

    database.init_db()

    assert test_database.is_file()
    assert set(inspect(database.engine).get_table_names()) >= {
        "properties",
        "property_images",
        "users",
    }
