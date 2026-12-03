"""Account detection and pending-link state management.

This module is responsible for:

1. Detecting whether an incoming WhatsApp phone/chat belongs to a new user,
   an existing user, an incomplete registration, a rejected applicant, or a
   conflict.
2. Storing a *pending link* request inside the existing
   ``AccountRegistrationSession.collected_data`` JSON field so that the
   association survives between separate HTTP webhook requests.
3. Completing the link when the user replies "link" in a subsequent request.

No new tables are introduced; the existing ``AccountRegistrationSession``
model is used as the persistent store for the pending-link state.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    AccountRegistrationSession,
    User,
    WhatsAppIdentity,
)
from app.services.phone_utils import normalize_phone_number, phone_representations

# A pending-link request expires after this many minutes of inactivity.
PENDING_LINK_TTL_MINUTES = 30


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def _get_possible_phones(norm: str) -> list[str]:
    """Return every stored format for the given E.164 number."""
    return phone_representations(norm)


def _find_user_by_phone(norm: str, db: Session) -> Optional[User]:
    """Look up a User whose stored phone number matches any common format."""
    possible = _get_possible_phones(norm)
    return db.scalar(select(User).where(or_(User.phone_number.in_(possible))))


def _find_session_by_phone(norm: str, user: Optional[User], db: Session) -> Optional[AccountRegistrationSession]:
    """Find an incomplete AccountRegistrationSession for this phone.

    Searches by both the user's stored phone (any legacy format) **and** the
    normalised incoming form so that sessions created before normalisation was
    enforced are still found.
    """
    phones_to_try = set(_get_possible_phones(norm))
    if user:
        phones_to_try.add(user.phone_number)

    return db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number.in_(phones_to_try),
            AccountRegistrationSession.current_step != "completed",
        )
    )


def _chat_already_linked_elsewhere(chat_id: str, user_phone: str, db: Session) -> bool:
    """Return True if the chat ID is already associated with a different phone."""
    if not chat_id:
        return False
    conflict = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.whatsapp_chat_id == chat_id,
            AccountRegistrationSession.phone_number != user_phone,
        )
    )
    return conflict is not None


# ---------------------------------------------------------------------------
# Core detection function
# ---------------------------------------------------------------------------


def detect_existing_account(
    phone: str,
    wa_chat_id: Optional[str],
    db: Session,
) -> dict:
    """Detect how to handle an incoming registration request.

    Returns a dict containing at minimum a ``status`` key.  Callers should
    switch on this key:

    ``new``
        No matching user, session, or identity.  Start fresh registration.

    ``resume_session``
        An incomplete ``AccountRegistrationSession`` exists.  Resume it.
        Dict also contains ``session_id``.

    ``recovery_possible``
        A ``User`` with ``account_status == 'Rejected'`` exists.  Allow the
        applicant to start a new session reusing the same user.
        Dict also contains ``user_id``.

    ``existing_user``
        An approved/pending user exists for this phone.  Prompt the user to
        reply "link" to associate this WhatsApp chat with their account.
        A *pending-link* record is written to their ``AccountRegistrationSession``
        (or a minimal session is created for that sole purpose).
        Dict also contains ``user_id``.

    ``conflict``
        The phone/chat ID is already linked to a different user.  No action.

    ``invalid``
        Phone number could not be normalised.
    """
    norm = normalize_phone_number(phone)
    if not norm:
        return {
            "status": "invalid",
            "message": "Phone number format not recognised. Please send a valid Nigerian mobile number.",
        }

    # 1. Find matching User (any stored format).
    user = _find_user_by_phone(norm, db)

    # 2. Check for an incomplete registration session first.
    session = _find_session_by_phone(norm, user, db)
    if session and session.current_step not in ("completed", "pending_link"):
        return {
            "status": "resume_session",
            "session_id": session.session_id,
            "message": "Welcome back! Resuming your previous registration step.",
        }

    # 3. No incomplete session – branch on user status.
    if user:
        if user.account_status == "Rejected":
            return {
                "status": "recovery_possible",
                "user_id": user.user_id,
                "message": (
                    "Your previous RentalVerify application was not approved. "
                    "You can start a new application using the same account. "
                    "Reply *1* to register as a Landlord or *2* to register as an Agent."
                ),
            }

        # Existing approved/pending user – guard against chat-ID hijack.
        if wa_chat_id and _chat_already_linked_elsewhere(wa_chat_id, user.phone_number, db):
            return {
                "status": "conflict",
                "message": "This WhatsApp chat is already linked to another account. Please contact support.",
            }

        # Legacy WhatsAppIdentity conflict check (phone stored in identity table).
        wa_identity = db.scalar(
            select(WhatsAppIdentity).where(
                WhatsAppIdentity.identity_type == "phone",
                WhatsAppIdentity.identity_value == user.phone_number,
                WhatsAppIdentity.user_id != user.user_id,
            )
        )
        if wa_identity:
            return {
                "status": "conflict",
                "message": "This phone number is linked to a different account. Please contact support.",
            }

        # Store a pending-link in the session so the reply "link" works
        # across a subsequent webhook request.
        _store_pending_link(user.user_id, norm, wa_chat_id, db)

        return {
            "status": "existing_user",
            "user_id": user.user_id,
            "message": (
                "Your phone number is already registered with RentalVerify.\n"
                "Reply *link* to connect this WhatsApp chat to your account, "
                "or contact support if you need assistance."
            ),
        }

    # 4. No user at all – check legacy WhatsAppIdentity (edge-case).
    possible = _get_possible_phones(norm)
    wa_identity = db.scalar(
        select(WhatsAppIdentity).where(
            WhatsAppIdentity.identity_type == "phone",
            WhatsAppIdentity.identity_value.in_(possible),
        )
    )
    if wa_identity:
        return {
            "status": "conflict",
            "message": "This phone number is linked to another RentalVerify account. Please contact support.",
        }

    # 5. Genuinely new user.
    return {"status": "new", "message": "Phone number is available for registration."}


# ---------------------------------------------------------------------------
# Pending-link state  (persisted in AccountRegistrationSession.collected_data)
# ---------------------------------------------------------------------------

_PENDING_LINK_STEP = "pending_link"


def _store_pending_link(
    user_id: str,
    norm_phone: str,
    wa_chat_id: Optional[str],
    db: Session,
) -> AccountRegistrationSession:
    """Create or update a minimal session that records a pending-link request.

    The session's ``current_step`` is set to ``'pending_link'`` so it is NOT
    picked up by the resume-session branch (which only resumes real
    registration steps).
    """
    session = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number == norm_phone,
        )
    )

    link_data = {
        "pending_link_user_id": user_id,
        "pending_link_chat_id": wa_chat_id,
        "pending_link_at": datetime.now(timezone.utc).isoformat(),
    }

    if session is None:
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=norm_phone,
            whatsapp_chat_id=wa_chat_id,
            current_step=_PENDING_LINK_STEP,
            collected_data=json.dumps(link_data),
            updated_at=datetime.now(timezone.utc),
        )
        db.add(session)
    else:
        # Merge link data into whatever was already in collected_data.
        existing = {}
        try:
            existing = json.loads(session.collected_data or "{}")
        except (ValueError, TypeError):
            pass
        existing.update(link_data)
        session.collected_data = json.dumps(existing)
        session.current_step = _PENDING_LINK_STEP
        session.whatsapp_chat_id = wa_chat_id
        session.updated_at = datetime.now(timezone.utc)

    db.commit()
    return session


def complete_pending_link(
    wa_chat_id: str,
    db: Session,
) -> dict:
    """Attempt to complete a pending-link request for the given chat ID.

    Called when the user sends the text "link" in a subsequent webhook request.

    Returns a dict:
        ``status``: ``"linked"`` | ``"not_found"`` | ``"expired"`` | ``"wrong_chat"``
        ``user_id``: the User.user_id when ``status == "linked"``
        ``message``: a human-readable reply for the bot to send.
    """
    # Find a session in the pending_link step whose chat matches.
    session = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.current_step == _PENDING_LINK_STEP,
            AccountRegistrationSession.whatsapp_chat_id == wa_chat_id,
        )
    )

    if session is None:
        return {
            "status": "not_found",
            "message": "There is no pending link request for this WhatsApp chat. Please send your phone number to start.",
        }

    # Validate TTL.
    try:
        data = json.loads(session.collected_data or "{}")
        link_at_str = data.get("pending_link_at", "")
        link_at = datetime.fromisoformat(link_at_str)
        if datetime.now(timezone.utc) - link_at > timedelta(minutes=PENDING_LINK_TTL_MINUTES):
            # Expired – clean up.
            db.delete(session)
            db.commit()
            return {
                "status": "expired",
                "message": "The link request has expired. Please send your phone number to try again.",
            }
    except (ValueError, KeyError):
        pass  # Malformed timestamp – proceed anyway (safe default).

    pending_user_id = data.get("pending_link_user_id") if 'data' in dir() else None
    if not pending_user_id:
        # Corrupt state – clean up.
        db.delete(session)
        db.commit()
        return {"status": "not_found", "message": "Link data is missing. Please send your phone number to try again."}

    user = db.get(User, pending_user_id)
    if user is None:
        db.delete(session)
        db.commit()
        return {"status": "not_found", "message": "Account not found. Please contact support."}

    # Create or update the WhatsAppIdentity (phone type).
    existing_identity = db.scalar(
        select(WhatsAppIdentity).where(
            WhatsAppIdentity.identity_type == "phone",
            WhatsAppIdentity.identity_value == user.phone_number,
        )
    )
    if existing_identity is None:
        new_identity = WhatsAppIdentity(
            identity_id=str(uuid.uuid4()),
            user_id=user.user_id,
            identity_type="phone",
            identity_value=user.phone_number,
            verified_at=datetime.now(timezone.utc),
        )
        db.add(new_identity)

    # Mark the session as completed so it does not appear as incomplete again.
    session.current_step = "completed"
    session.whatsapp_chat_id = wa_chat_id
    session.updated_at = datetime.now(timezone.utc)
    db.commit()

    return {
        "status": "linked",
        "user_id": user.user_id,
        "message": (
            f"✅ This WhatsApp chat is now linked to your RentalVerify account ({user.full_name}).\n"
            "You can now use your account as normal."
        ),
    }
