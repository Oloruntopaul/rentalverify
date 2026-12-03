"""Persist renter interest and coordinate consent-based contact requests."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import AccountRegistrationSession, Property, PropertyInterest, User
from app.services.openwa_service import send_whatsapp_message
from app.services.phone_utils import normalize_phone_number, phone_representations
from app.services.property_eligibility import renter_eligibility_criteria


logger = logging.getLogger(__name__)
INTEREST_COMMAND = re.compile(
    r"^(?:yes|y|interested|interest|request)(?:\s+in)?\s+(PROP-\d+)$",
    re.IGNORECASE,
)
YES_ANSWERS = {"yes", "y", "connect", "connect me", "please"}
NO_ANSWERS = {"no", "n", "not now"}


def handle_interest_message(db: Session, renter_phone: str, message: str) -> str | None:
    """Handle an interest or introduction reply; return None for other text."""
    normalized_phone = normalize_phone_number(renter_phone)
    if normalized_phone is None:
        return None
    session = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number.in_(
                phone_representations(normalized_phone)
            )
        )
    )
    if session is None:
        return None
    state = _read_state(session)
    answer = (message or "").strip()
    lowered = answer.casefold()

    if session.current_step == "interest_contact_confirmation":
        interest_id = state.get("contact_interest_id")
        interest = db.get(PropertyInterest, interest_id) if interest_id else None
        if interest is None or interest.renter_whatsapp_number != normalized_phone:
            _clear_contact_prompt(db, session, state)
            return "That contact request could not be found. Please choose a property from your latest results again."
        if lowered in NO_ANSWERS:
            _clear_contact_prompt(db, session, state)
            db.commit()
            return "No problem. Your property interest is saved without an introduction request."
        if lowered not in YES_ANSWERS:
            return "Would you like us to connect you with the agent or landlord? Reply YES or NO."
        return _request_introduction(db, session, state, interest)

    match = INTEREST_COMMAND.fullmatch(answer)
    property_id = None
    if match:
        result_ids = _property_ids(state)
        property_record = db.scalar(
            select(Property).where(
                func.upper(Property.property_code) == match.group(1).upper()
            )
        )
        if property_record is None or property_record.property_id not in result_ids:
            return "That property is not in your latest search results. Search again and choose one of the displayed PROP references."
        property_id = property_record.property_id
    elif lowered in YES_ANSWERS:
        property_id = state.get("selected_property_id")
        if property_id is None:
            if _property_ids(state):
                return "Please choose a property first, then reply YES PROP-reference, for example YES PROP-1042."
            return None
    elif lowered in NO_ANSWERS and state.get("selected_property_id"):
        return "No problem. You can choose another property or search again whenever you like."
    else:
        return None

    if property_id not in _property_ids(state):
        return "Please choose a property from your latest search results first."
    property_record = db.scalar(
        select(Property).where(
            Property.property_id == property_id,
            *renter_eligibility_criteria(),
        )
    )
    if property_record is None:
        return "That property is no longer available. Search again to see current verified listings."

    interest = _save_interest(db, normalized_phone, property_record)
    if interest.contact_requested:
        return "Your introduction request is already recorded. RentalVerify will coordinate the next step."
    state["contact_interest_id"] = interest.interest_id
    state["contact_property_id"] = property_record.property_id
    session.current_step = "interest_contact_confirmation"
    session.collected_data = json.dumps(state, ensure_ascii=False)
    session.updated_at = datetime.now(timezone.utc)
    db.commit()
    return (
        f"Thanks for your interest in {property_record.property_code}. "
        "Would you like us to connect you with the property's agent or landlord? Reply YES or NO."
    )


def _save_interest(
    db: Session,
    renter_phone: str,
    property_record: Property,
) -> PropertyInterest:
    interest = db.scalar(
        select(PropertyInterest).where(
            PropertyInterest.property_id == property_record.property_id,
            PropertyInterest.renter_whatsapp_number == renter_phone,
        )
    )
    if interest is not None:
        return interest

    renter = db.scalar(
        select(User).where(User.phone_number.in_(phone_representations(renter_phone)))
    )
    contact_user = db.get(User, property_record.submitter_id)
    if contact_user is not None and contact_user.user_role not in {"Landlord", "Agent"}:
        contact_user = None
    interest = PropertyInterest(
        property_id=property_record.property_id,
        renter_user_id=renter.user_id if renter else None,
        renter_whatsapp_number=renter_phone,
        contact_user_id=contact_user.user_id if contact_user else None,
        status="Interested",
        contact_requested=False,
        notification_status="Not requested",
    )
    db.add(interest)
    try:
        db.commit()
        return interest
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(PropertyInterest).where(
                PropertyInterest.property_id == property_record.property_id,
                PropertyInterest.renter_whatsapp_number == renter_phone,
            )
        )
        if existing is None:
            raise
        return existing


def _request_introduction(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
    interest: PropertyInterest,
) -> str:
    if interest.contact_requested:
        return "Your introduction request is already recorded. RentalVerify will coordinate the next step."

    property_record = db.scalar(
        select(Property).where(
            Property.property_id == interest.property_id,
            *renter_eligibility_criteria(),
        )
    )
    if property_record is None:
        _clear_contact_prompt(db, session, state)
        db.commit()
        return "That property is no longer available. Your interest is saved, but no introduction was requested."

    interest.contact_requested = True
    interest.status = "Pending"
    interest.notification_status = "Pending"
    interest.updated_at = datetime.now(timezone.utc)
    db.commit()

    contact = interest.contact_user
    contact_phone = normalize_phone_number(contact.phone_number) if contact else None
    can_notify = bool(
        contact
        and contact.user_role in {"Landlord", "Agent"}
        and contact.account_status == "Approved"
        and contact.whatsapp_notifications_consent
        and contact.phone_verified_at is not None
        and contact_phone
    )
    if not can_notify:
        interest.notification_status = "Unavailable"
        db.commit()
        _clear_contact_prompt(db, session, state)
        db.commit()
        return (
            "Your contact request is recorded. An administrator will coordinate "
            "an introduction because the listing contact is not available for direct WhatsApp notification."
        )

    contact_chat_id = f"{contact_phone.lstrip('+')}@c.us"
    notification = (
        f"RentalVerify: A renter requested an introduction for "
        f"{property_record.property_code if property_record else 'a property listing'} "
        f"in {property_record.location if property_record else 'your listing'}. "
        f"You can reply to the renter at {interest.renter_whatsapp_number}."
    )
    try:
        send_whatsapp_message(contact_chat_id, notification)
        interest.notification_status = "Sent"
        reply = "Your request is recorded. The agent or landlord has been notified about your interest."
    except Exception:
        logger.warning("OpenWA could not deliver a property-interest notification.")
        interest.notification_status = "Failed"
        reply = (
            "Your request is recorded, but the listing contact could not be reached through WhatsApp. "
            "An administrator can coordinate the introduction."
        )
    db.commit()
    _clear_contact_prompt(db, session, state)
    db.commit()
    return reply


def _clear_contact_prompt(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
) -> None:
    state.pop("contact_interest_id", None)
    state.pop("contact_property_id", None)
    session.current_step = "menu"
    session.collected_data = json.dumps(state, ensure_ascii=False)
    session.updated_at = datetime.now(timezone.utc)


def _read_state(session: AccountRegistrationSession) -> dict:
    try:
        value = json.loads(session.collected_data or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _property_ids(state: dict) -> list[str]:
    value = state.get("last_search_property_ids")
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
