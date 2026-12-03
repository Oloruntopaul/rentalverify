"""Global WhatsApp conversation navigation commands."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AccountRegistrationSession,
    ConversationSession,
    Property,
    User,
)
from app.services.phone_utils import normalize_phone_number, phone_representations


WELCOME_MENU = (
    "Welcome to RentalVerify! 👋\n\n"
    "I can help you find a property, list your property or get assistance as an agent.\n\n"
    "How can I help you today?\n\n"
    "1. I'm looking for a property (Renter)\n"
    "2. I want to list my property (Landlord)\n"
    "3. I'm an Agent\n\n"
    "Please reply with 1, 2 or 3."
)

MENU_COMMANDS = {"menu", "hello", "hi", "start"}
PROPERTY_PROCESS = "Property submission"
TERMINAL_STEPS = {"completed", "cancelled"}


def navigation_command(message: str) -> str | None:
    """Return the normalized navigation command, if this is one."""
    command = (message or "").strip().casefold()
    if command in MENU_COMMANDS:
        return "menu"
    if command in {"cancel", "restart"}:
        return command
    return None


def handle_navigation_command(
    db: Session,
    phone_number: str,
    chat_id: str,
    message: str,
    *,
    user_id: str | None = None,
) -> str | None:
    """Reset or cancel active sessions without deleting saved records."""
    command = navigation_command(message)
    if command is None:
        return None

    now = datetime.now(timezone.utc)
    registration = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number == phone_number
        )
    )
    user = db.get(User, user_id) if user_id else _find_user(db, phone_number)
    if user_id is None and user is not None:
        user_id = user.user_id

    property_session = None
    if user_id:
        property_session = db.scalar(
            select(ConversationSession)
            .where(
                ConversationSession.user_id == user_id,
                ConversationSession.process_type == PROPERTY_PROCESS,
                ConversationSession.current_step.not_in(TERMINAL_STEPS),
            )
            .order_by(
                ConversationSession.updated_at.desc(),
                ConversationSession.session_id.desc(),
            )
            .limit(1)
        )

    saved_property_code = _saved_property_code(db, property_session)

    if command == "restart" and property_session is not None:
        if property_session.current_step.startswith("resubmission_"):
            data = _read_data(property_session)
            property_code = data.get("property_code") or saved_property_code
            reference = f" for {property_code}" if property_code else ""
            if property_session.current_step == "resubmission_details":
                return (
                    f"Your resubmission{reference} is saved. "
                    "Please continue with the additional details requested by the administrator."
                )
            return (
                f"Your resubmission{reference} is saved. "
                "Continue sending updated photos or supporting documents, then reply Done."
            )

        property_session.current_step = "role"
        property_session.collected_data = "{}"
        property_session.updated_at = now
        db.commit()
        prefix = (
            f"Your earlier property {saved_property_code} remains saved for administrator review.\n\n"
            if saved_property_code
            else ""
        )
        return (
            prefix
            + "Welcome to RentalVerify property submission. "
            "I'll ask a few questions about your property.\n\n"
            "Are you submitting as a Landlord or an Agent?"
        )

    if command == "restart" and registration is not None:
        data = _read_data(registration)
        if registration.current_step == "registration_document":
            return "Your application is already submitted and remains Pending. Please upload the identity document and reply Done."
        if registration.current_step.startswith("registration_"):
            role = data.get("user_role")
            if role in {"Landlord", "Agent"}:
                registration.current_step = "registration_name"
                registration.collected_data = json.dumps(
                    {"user_role": role}, ensure_ascii=False
                )
                registration.whatsapp_chat_id = chat_id
                registration.updated_at = now
                db.commit()
                return f"Let's restart your {role} application. What is your full name?"

        if registration.current_step.startswith("renter_"):
            registration.current_step = "renter_location"
            registration.collected_data = "{}"
            registration.whatsapp_chat_id = chat_id
            registration.updated_at = now
            db.commit()
            return "Let's start your property search again. Which area or neighbourhood are you looking in?"

    if command in {"menu", "cancel"}:
        if property_session is not None:
            property_session.current_step = "cancelled"
            property_session.updated_at = now

        if registration is None:
            registration = AccountRegistrationSession(
                session_id=str(uuid.uuid4()),
                phone_number=phone_number,
                whatsapp_chat_id=chat_id,
                current_step="menu",
                collected_data="{}",
                updated_at=now,
            )
            db.add(registration)
        else:
            registration.whatsapp_chat_id = chat_id
            registration.current_step = "menu"
            registration.collected_data = "{}"
            registration.updated_at = now

        db.commit()
        if command == "cancel" and saved_property_code:
            return (
                f"Your conversation was cancelled. Property {saved_property_code} "
                "was already saved and remains in the review queue.\n\n"
                + WELCOME_MENU
            )
        return WELCOME_MENU

    # Restart without an active journey returns to the top-level menu.
    if registration is None:
        registration = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone_number,
            whatsapp_chat_id=chat_id,
            current_step="menu",
            collected_data="{}",
            updated_at=now,
        )
        db.add(registration)
    else:
        registration.whatsapp_chat_id = chat_id
        registration.current_step = "menu"
        registration.collected_data = "{}"
        registration.updated_at = now
    db.commit()
    return WELCOME_MENU


def _find_user(db: Session, phone_number: str) -> User | None:
    normalized = normalize_phone_number(phone_number)
    if normalized is None:
        return None
    matches = db.scalars(
        select(User).where(User.phone_number.in_(phone_representations(normalized)))
    ).all()
    return matches[0] if len(matches) == 1 else None


def _normalize_phone(value: str | None) -> str | None:
    return normalize_phone_number(value or "")


def _read_data(session: AccountRegistrationSession) -> dict:
    try:
        data = json.loads(session.collected_data or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _saved_property_code(
    db: Session,
    session: ConversationSession | None,
) -> str | None:
    if session is None:
        return None
    try:
        data = json.loads(session.collected_data or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    property_id = data.get("property_id") if isinstance(data, dict) else None
    if not property_id:
        return None
    property_record = db.get(Property, property_id)
    if property_record is None:
        return None
    return property_record.property_code
