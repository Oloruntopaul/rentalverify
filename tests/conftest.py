"""Safety boundaries for the automated test suite.

The application defaults to the project rental.db and uploads directory.
Tests override those paths before importing any application modules, and the
session hooks verify that the configured production artifacts remain intact.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

import pytest
from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parents[1]
_dotenv = dotenv_values(PROJECT_ROOT / ".env") if (PROJECT_ROOT / ".env").is_file() else {}
_configured_database = os.environ.get("DATABASE_PATH") or _dotenv.get("DATABASE_PATH")
PROTECTED_DATABASE_PATH = Path(
    _configured_database or PROJECT_ROOT / "rental.db"
).expanduser().resolve()
PROTECTED_UPLOADS_PATH = (PROJECT_ROOT / "uploads").resolve()

_TEST_DIRECTORY = tempfile.TemporaryDirectory(prefix="rentalverify-pytest-")
TEST_ROOT = Path(_TEST_DIRECTORY.name).resolve()
TEST_DATABASE_PATH = TEST_ROOT / "rentalverify_test.sqlite"
TEST_UPLOADS_PATH = TEST_ROOT / "uploads"

_SYSTEM_TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
if not TEST_ROOT.is_relative_to(_SYSTEM_TEMP_ROOT):
    raise RuntimeError("The test workspace must be inside the system temporary directory.")
if TEST_ROOT == PROJECT_ROOT or TEST_ROOT.is_relative_to(PROJECT_ROOT):
    raise RuntimeError("The test workspace must not be inside the project directory.")
if PROTECTED_DATABASE_PATH == TEST_DATABASE_PATH:
    raise RuntimeError("The isolated test database cannot be the configured production database.")

# Set this before importing app.database: its Engine is created at module import.
os.environ["DATABASE_PATH"] = str(TEST_DATABASE_PATH)
os.environ["RENTALVERIFY_PROTECTED_DATABASE_PATH"] = str(PROTECTED_DATABASE_PATH)
os.environ["RENTALVERIFY_TEST_DATABASE_PATH"] = str(TEST_DATABASE_PATH)
os.environ["RENTALVERIFY_TEST_ROOT"] = str(TEST_ROOT)

if "app.database" in sys.modules:
    loaded_database = sys.modules["app.database"]
    loaded_path = Path(loaded_database.DATABASE_PATH).resolve()
    if loaded_path == PROTECTED_DATABASE_PATH:
        raise RuntimeError(
            "app.database was imported before test isolation and is connected to the configured production database."
        )

from app import database  # noqa: E402

if database.DATABASE_PATH.resolve() != TEST_DATABASE_PATH:
    raise RuntimeError("The application database Engine is not using the isolated test database.")

# Redirect application write paths that otherwise derive directly from __file__.
from app.services import document_upload, image_upload  # noqa: E402
from app.services import property_image_viewing, property_verification  # noqa: E402

image_upload.UPLOAD_DIR = TEST_UPLOADS_PATH / "properties"
document_upload.DOCUMENT_ROOT = TEST_UPLOADS_PATH / "documents"
document_upload.PROJECT_ROOT = TEST_ROOT
property_verification.PROJECT_ROOT = TEST_ROOT
property_verification.UPLOAD_ROOT = TEST_UPLOADS_PATH
property_image_viewing.PROJECT_ROOT = TEST_ROOT
property_image_viewing.IMAGE_ROOT = (TEST_UPLOADS_PATH / "properties").resolve()

# Admin routes use this root to resolve private document URLs. Their template
# directory was resolved at import time and remains the real, read-only source.
from app.routes import auth as auth_routes  # noqa: E402

auth_routes.PROJECT_ROOT = TEST_ROOT


def _protected_artifact_fingerprint() -> dict[str, tuple]:
    """Fingerprint the configured database, its journal files, and uploads tree."""
    entries: dict[str, tuple] = {}
    database_files = (
        PROTECTED_DATABASE_PATH,
        Path(f"{PROTECTED_DATABASE_PATH}-wal"),
        Path(f"{PROTECTED_DATABASE_PATH}-shm"),
        Path(f"{PROTECTED_DATABASE_PATH}-journal"),
    )
    for path in database_files:
        label = str(path)
        if path.is_file():
            stat = path.stat()
            entries[label] = (
                "file",
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        else:
            entries[label] = ("missing",)

    if PROTECTED_UPLOADS_PATH.exists():
        paths = [PROTECTED_UPLOADS_PATH, *PROTECTED_UPLOADS_PATH.rglob("*")]
        for path in sorted(paths):
            label = str(path)
            try:
                stat = path.lstat()
            except FileNotFoundError:
                entries[label] = ("missing",)
                continue
            if path.is_symlink():
                entries[label] = ("symlink", os.readlink(path), stat.st_mtime_ns)
            elif path.is_dir():
                entries[label] = ("directory", stat.st_mtime_ns)
            elif path.is_file():
                entries[label] = (
                    "file",
                    stat.st_size,
                    stat.st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
    else:
        entries[str(PROTECTED_UPLOADS_PATH)] = ("missing",)
    return entries


_SESSION_START_FINGERPRINT: dict[str, tuple] | None = None


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    global _SESSION_START_FINGERPRINT
    _SESSION_START_FINGERPRINT = _protected_artifact_fingerprint()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    try:
        before = _SESSION_START_FINGERPRINT or {}
        after = _protected_artifact_fingerprint()
        changed = sorted(
            path
            for path in before.keys() | after.keys()
            if before.get(path) != after.get(path)
        )
        if changed:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            message = "Test isolation violation: configured production artifacts changed: " + ", ".join(changed)
            if reporter:
                reporter.write_sep("!", message)
            else:
                print(message, file=sys.stderr)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
    finally:
        # This path is created by TemporaryDirectory under the system temp root.
        if TEST_ROOT.is_relative_to(_SYSTEM_TEMP_ROOT) and not TEST_ROOT.is_relative_to(PROJECT_ROOT):
            database.engine.dispose()
            _TEST_DIRECTORY.cleanup()


@pytest.fixture
def production_artifact_guard():
    """Assert this test leaves configured production files byte-for-byte intact."""
    before = _protected_artifact_fingerprint()
    yield
    after = _protected_artifact_fingerprint()
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    assert not changed, "Test modified protected production artifacts: " + ", ".join(changed)
