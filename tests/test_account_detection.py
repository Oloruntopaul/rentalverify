"""Tests for phone_utils and account_detection (Phase 2 – corrected).

All tests run against an isolated in-memory SQLite database.  No production
records are read or written.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import (
    AccountRegistrationSession,
    User,
    WhatsAppIdentity,
)
from app.services.phone_utils import normalize_phone_number, phone_representations
from app.services.account_detection import (
    PENDING_LINK_TTL_MINUTES,
    complete_pending_link,
    detect_existing_account,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db():
    """In-memory SQLite session, isolated per test."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def _make_user(
    db,
    phone: str,
    role: str = "Landlord",
    status: str = "Approved",
    name: str = "Test User",
) -> User:
    user = User(
        user_id=str(uuid.uuid4()),
        full_name=name,
        phone_number=phone,
        user_role=role,
        account_status=status,
        created_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.commit()
    return user


def _make_session(
    db,
    phone: str,
    step: str = "awaiting_name",
    chat_id: str | None = None,
    data: dict | None = None,
) -> AccountRegistrationSession:
    s = AccountRegistrationSession(
        session_id=str(uuid.uuid4()),
        phone_number=phone,
        whatsapp_chat_id=chat_id,
        current_step=step,
        collected_data=json.dumps(data or {}),
        updated_at=datetime.now(timezone.utc),
    )
    db.add(s)
    db.commit()
    return s


# ---------------------------------------------------------------------------
# phone_utils tests
# ---------------------------------------------------------------------------


class TestNormalizePhoneNumber:
    @pytest.mark.parametrize("raw,expected", [
        ("+2348012345678", "+2348012345678"),
        ("08012345678", "+2348012345678"),
        ("2348012345678", "+2348012345678"),
        ("0 801 234 5678", "+2348012345678"),
        ("00 234 801 234 5678", "+2348012345678"),
        ("+234-801-234-5678", "+2348012345678"),
        ("(+234) 801 234 5678", "+2348012345678"),
    ])
    def test_valid_nigerian_formats(self, raw, expected):
        assert normalize_phone_number(raw) == expected

    @pytest.mark.parametrize("raw", [
        "", None, "123", "+1 650 555 0001", "not_a_number",
        "+44 7700 900000",
    ])
    def test_invalid_or_non_nigerian(self, raw):
        result = normalize_phone_number(raw) if raw is not None else normalize_phone_number("")
        assert result is None

    def test_representations_all_three_forms(self):
        reps = phone_representations("+2348012345678")
        assert "+2348012345678" in reps
        assert "2348012345678" in reps
        assert "08012345678" in reps
        assert len(reps) == 3


# ---------------------------------------------------------------------------
# detect_existing_account tests
# ---------------------------------------------------------------------------


class TestDetectExistingAccount:

    # --- New user ---

    def test_brand_new_user(self, db):
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "new"

    def test_brand_new_user_local_format(self, db):
        """Incoming local format, nothing in DB → new."""
        result = detect_existing_account("08012345678", "chat1@c.us", db)
        assert result["status"] == "new"

    # --- Existing user, stored in various legacy formats ---

    def test_incoming_e164_matches_stored_local(self, db):
        """Stored as 08012345678, incoming as +2348012345678 → existing_user."""
        _make_user(db, "08012345678")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] in ("existing_user", "resume_session")

    def test_incoming_e164_matches_stored_country(self, db):
        """Stored as 2348012345678, incoming as +2348012345678 → existing_user."""
        _make_user(db, "2348012345678")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] in ("existing_user", "resume_session")

    def test_incoming_local_matches_stored_e164(self, db):
        """Stored as +2348012345678, incoming as 08012345678 → existing_user."""
        _make_user(db, "+2348012345678")
        result = detect_existing_account("08012345678", "chat1@c.us", db)
        assert result["status"] in ("existing_user", "resume_session")

    # --- Rejected applicant recovery ---

    def test_rejected_user_no_wa_identity(self, db):
        """Rejected user with no WhatsApp identity can still recover."""
        _make_user(db, "+2348012345678", status="Rejected")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "recovery_possible"
        assert "user_id" in result

    def test_rejected_user_stored_local_format(self, db):
        """Rejected user stored with local phone format → recovery_possible."""
        _make_user(db, "08012345678", status="Rejected")
        result = detect_existing_account("+2348012345678", "chat2@c.us", db)
        assert result["status"] == "recovery_possible"

    # --- Resume incomplete session ---

    def test_resume_session_stored_normalized(self, db):
        """Incomplete session stored with E.164 phone → resume."""
        _make_session(db, "+2348012345678", step="awaiting_name")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "resume_session"
        assert "session_id" in result

    def test_resume_session_stored_local_format(self, db):
        """Incomplete session stored with local format → resume when incoming is E.164."""
        _make_session(db, "08012345678", step="awaiting_email")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "resume_session"

    def test_resume_returns_correct_session_id(self, db):
        s = _make_session(db, "+2348012345678", step="awaiting_role")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "resume_session"
        assert result["session_id"] == s.session_id

    # --- Existing approved user – pending link ---

    def test_approved_user_gets_link_prompt(self, db):
        _make_user(db, "+2348012345678", status="Approved")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "existing_user"
        assert "link" in result["message"].lower()

    def test_approved_landlord_no_registration_session_created(self, db):
        """detect_existing_account must not create a registration session for an approved user."""
        # It creates a pending_link session, not a registration session.
        from sqlalchemy import select as sa_select, func
        _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        # The session that is created should have step="pending_link", not an
        # actual registration step like "awaiting_name".
        sessions = db.scalars(
            sa_select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == "+2348012345678"
            )
        ).all()
        for s in sessions:
            assert s.current_step == "pending_link", (
                f"Expected pending_link but found {s.current_step}"
            )

    # --- Conflict ---

    def test_chat_already_linked_to_different_phone(self, db):
        """chat2@c.us is already associated with another user's phone."""
        _make_user(db, "+2348012345678", status="Approved")
        _make_user(db, "+2348098765432", status="Approved")
        # Link chat2@c.us to the second user via a completed session.
        _make_session(db, "+2348098765432", step="completed", chat_id="chat2@c.us")
        result = detect_existing_account("+2348012345678", "chat2@c.us", db)
        assert result["status"] == "conflict"

    def test_legacy_wa_identity_conflict(self, db):
        """A WhatsAppIdentity (phone type) linked to a different user → conflict."""
        user1 = _make_user(db, "+2348012345678")
        user2 = _make_user(db, "+2348011111111")
        # Artificially attach user1's phone to user2 via identity table.
        identity = WhatsAppIdentity(
            identity_id=str(uuid.uuid4()),
            user_id=user2.user_id,
            identity_type="phone",
            identity_value="+2348012345678",   # belongs to user1
            verified_at=None,
            created_at=datetime.now(timezone.utc),
        )
        db.add(identity)
        db.commit()
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "conflict"

    # --- Invalid phone ---

    def test_invalid_phone_returns_invalid(self, db):
        result = detect_existing_account("not_a_number", "chat1@c.us", db)
        assert result["status"] == "invalid"

    def test_non_nigerian_number_returns_invalid(self, db):
        result = detect_existing_account("+447700900000", "chat1@c.us", db)
        assert result["status"] == "invalid"


# ---------------------------------------------------------------------------
# Pending-link / complete_pending_link tests
# ---------------------------------------------------------------------------


class TestPendingLink:

    def test_complete_link_survives_across_requests(self, db):
        """Pending link stored in request-1 is found in request-2 (different call)."""
        user = _make_user(db, "+2348012345678", status="Approved")
        # Simulate request-1: detect → stores pending_link
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        # Simulate request-2: user replies "link" (new DB session reused via fixture)
        result = complete_pending_link("chat1@c.us", db)
        assert result["status"] == "linked"
        assert result["user_id"] == user.user_id

    def test_unrelated_chat_cannot_complete_pending_link(self, db):
        """chat2@c.us cannot complete a pending-link that was initiated for chat1@c.us."""
        _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        result = complete_pending_link("chat2@c.us", db)
        assert result["status"] == "not_found"

    def test_expired_link_is_rejected(self, db):
        """A pending-link that is older than TTL is rejected and cleaned up."""
        user = _make_user(db, "+2348012345678", status="Approved")
        # Directly create an expired pending_link session.
        old_time = (
            datetime.now(timezone.utc) - timedelta(minutes=PENDING_LINK_TTL_MINUTES + 5)
        ).isoformat()
        _make_session(
            db,
            "+2348012345678",
            step="pending_link",
            chat_id="chat1@c.us",
            data={
                "pending_link_user_id": user.user_id,
                "pending_link_chat_id": "chat1@c.us",
                "pending_link_at": old_time,
            },
        )
        result = complete_pending_link("chat1@c.us", db)
        assert result["status"] == "expired"

    def test_linking_creates_whatsapp_identity(self, db):
        """Completing a link persists a WhatsAppIdentity row."""
        from sqlalchemy import select as sa_select
        user = _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        complete_pending_link("chat1@c.us", db)
        identity = db.scalar(
            sa_select(WhatsAppIdentity).where(
                WhatsAppIdentity.user_id == user.user_id,
                WhatsAppIdentity.identity_type == "phone",
            )
        )
        assert identity is not None
        assert identity.identity_value == "+2348012345678"

    def test_repeated_linking_no_duplicate_identity(self, db):
        """Calling complete_pending_link twice does not create duplicate identities."""
        from sqlalchemy import select as sa_select, func
        user = _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        complete_pending_link("chat1@c.us", db)
        # Second attempt: re-create a pending link and link again.
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        complete_pending_link("chat1@c.us", db)
        count = db.scalar(
            sa_select(func.count()).select_from(WhatsAppIdentity).where(
                WhatsAppIdentity.user_id == user.user_id,
                WhatsAppIdentity.identity_type == "phone",
            )
        )
        assert count == 1

    def test_approved_landlord_remains_approved_after_linking(self, db):
        """Linking must not alter the user's role or account_status."""
        user = _make_user(db, "+2348012345678", role="Landlord", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        complete_pending_link("chat1@c.us", db)
        db.expire(user)
        refreshed = db.get(User, user.user_id)
        assert refreshed.account_status == "Approved"
        assert refreshed.user_role == "Landlord"

    def test_approved_agent_remains_agent_after_linking(self, db):
        user = _make_user(db, "+2348019999999", role="Agent", status="Approved")
        detect_existing_account("+2348019999999", "chatA@c.us", db)
        complete_pending_link("chatA@c.us", db)
        db.expire(user)
        refreshed = db.get(User, user.user_id)
        assert refreshed.account_status == "Approved"
        assert refreshed.user_role == "Agent"

    def test_linking_does_not_create_registration_session(self, db):
        """After linking, there must be no open registration session for an approved user."""
        from sqlalchemy import select as sa_select
        _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        complete_pending_link("chat1@c.us", db)
        # The session created for pending_link must be marked 'completed'.
        sessions = db.scalars(
            sa_select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == "+2348012345678"
            )
        ).all()
        for s in sessions:
            assert s.current_step == "completed", (
                f"Unexpected open session step: {s.current_step}"
            )

    def test_no_pending_link_returns_not_found(self, db):
        result = complete_pending_link("nobody@c.us", db)
        assert result["status"] == "not_found"


# ---------------------------------------------------------------------------
# Duplicate-account / session prevention
# ---------------------------------------------------------------------------


class TestDuplicatePrevention:

    def test_repeated_detection_same_phone_no_new_user(self, db):
        """Calling detect_existing_account twice with the same phone must not
        create a second User row."""
        from sqlalchemy import select as sa_select, func
        _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        count = db.scalar(
            sa_select(func.count()).select_from(User).where(
                User.phone_number.in_(["+2348012345678", "2348012345678", "08012345678"])
            )
        )
        assert count == 1

    def test_repeated_detection_no_duplicate_pending_link_session(self, db):
        """Two consecutive detect calls for an approved user produce at most one session."""
        from sqlalchemy import select as sa_select, func
        _make_user(db, "+2348012345678", status="Approved")
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        detect_existing_account("+2348012345678", "chat1@c.us", db)
        count = db.scalar(
            sa_select(func.count()).select_from(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == "+2348012345678"
            )
        )
        assert count == 1

    def test_rejected_reapplication_no_new_user(self, db):
        """Detecting a rejected user returns recovery_possible without creating a new User."""
        from sqlalchemy import select as sa_select, func
        original = _make_user(db, "+2348012345678", status="Rejected")
        result = detect_existing_account("+2348012345678", "chat1@c.us", db)
        assert result["status"] == "recovery_possible"
        assert result["user_id"] == original.user_id
        count = db.scalar(
            sa_select(func.count()).select_from(User)
        )
        assert count == 1
