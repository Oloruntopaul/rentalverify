"""Renter result selection and safe property-photo loading."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import PROJECT_ROOT
from app.models import AccountRegistrationSession, Property, PropertyImage
from app.services.property_eligibility import (
    is_renter_eligible,
    renter_eligibility_criteria,
)
from app.services.whatsapp_navigation import handle_navigation_command


IMAGE_ROOT = (PROJECT_ROOT / "uploads" / "properties").resolve()
MAX_PHOTOS_PER_BATCH = 3
MAX_PHOTO_BYTES = 5 * 1024 * 1024
PROPERTY_CODE = re.compile(r"PROP-\d+", re.I)
PHOTO_INTENT = re.compile(r"\b(?:photos?|pictures?|images?)\b", re.I)
GLOBAL_COMMANDS = {"menu", "cancel", "restart", "hello", "hi", "start"}

RESULTS_MENU = (
    "\n\nChoose an option:\n"
    "1. View property photos\n"
    "2. View another property\n"
    "3. Search with different preferences\n"
    "4. Return to the main menu\n"
    "You can also send a displayed PROP reference to view its photos."
)

AFTER_PHOTOS_MENU = (
    "\n\nWhat would you like to do next?\n"
    "1. View the next property's photos\n"
    "2. View these photos again\n"
    "3. Search with different preferences\n"
    "4. Return to the main menu"
)


@dataclass(frozen=True)
class PropertyPhoto:
    image_id: str
    content: bytes
    mime_type: str
    caption: str


@dataclass(frozen=True)
class PropertyPhotoBatch:
    is_available: bool
    property_code: str | None = None
    address: str | None = None
    photos: tuple[PropertyPhoto, ...] = ()
    offset: int = 0
    total: int = 0
    skipped_files: int = 0


@dataclass(frozen=True)
class ImageRequestResult:
    handled: bool
    reply: str = ""
    property_id: str | None = None
    photo_offset: int = 0


def handle_image_request(db: Session, phone: str, message: str) -> ImageRequestResult:
    """Handle the result menu, property selection and photo navigation commands."""
    answer = (message or "").strip()
    if not answer or answer.casefold() in GLOBAL_COMMANDS:
        return ImageRequestResult(False)
    if re.fullmatch(r"(?:resubmit|update)\s+PROP-\d+", answer, re.I):
        return ImageRequestResult(False)

    session = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number == phone
        )
    )
    if session is None:
        if PHOTO_INTENT.search(answer):
            return ImageRequestResult(
                True, "Search for properties first, then choose a result to view its photos."
            )
        return ImageRequestResult(False)

    state = _read_state(session)
    property_ids = _property_ids(state)
    active_results = bool(property_ids) and session.current_step == "menu"
    if not active_results:
        if PHOTO_INTENT.search(answer):
            return ImageRequestResult(
                True, "Search for properties first, then choose a result to view its photos."
            )
        return ImageRequestResult(False)

    pending = state.get("property_selection_pending")
    if pending in {"photos", "details"}:
        return _handle_pending_selection(db, session, state, answer, pending)

    code_match = PROPERTY_CODE.fullmatch(answer)
    if code_match:
        selected = _resolve_result(db, property_ids, code_match.group(0))
        if selected is None:
            return ImageRequestResult(
                True,
                "That property is not in your latest results or is no longer Approved and Available."
                + RESULTS_MENU,
            )
        index, record = selected
        return _start_photo_delivery(db, session, state, index, record)

    stage = state.get("result_menu_stage", "results")
    choice = _normalize_choice(answer, after_photos=stage == "after_photos")
    if stage == "after_photos":
        return _handle_after_photos(db, session, state, property_ids, choice)
    return _handle_results_menu(db, session, state, property_ids, choice)


def _handle_results_menu(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
    property_ids: list[str],
    choice: str,
) -> ImageRequestResult:
    if choice == "photos":
        selected_id = state.get("selected_property_id")
        if selected_id:
            selected = _resolve_selected_id(db, property_ids, selected_id)
            if selected is not None:
                return _start_photo_delivery(db, session, state, *selected)
        available = _available_results(db, property_ids)
        if not available:
            return ImageRequestResult(
                True,
                "None of your latest results is still Approved and Available. Choose 3 to search again or 4 for the main menu.",
            )
        if len(available) == 1:
            index, record = available[0]
            return _start_photo_delivery(db, session, state, index, record)
        state["property_selection_pending"] = "photos"
        _save_state(db, session, state)
        return ImageRequestResult(True, _selection_prompt(available, "photos"))

    if choice == "browse":
        available = _available_results(db, property_ids)
        if len(available) < 2:
            return ImageRequestResult(
                True,
                "There is no other Approved and Available match in your latest results."
                + RESULTS_MENU,
            )
        state["property_selection_pending"] = "details"
        _save_state(db, session, state)
        return ImageRequestResult(True, _selection_prompt(available, "details"))

    if choice == "search":
        return _begin_search(db, session)
    if choice == "menu":
        return _return_to_main_menu(db, session)
    if choice == "more":
        return ImageRequestResult(True, "Choose 1 to view photos or 2 to browse another property." + RESULTS_MENU)
    return ImageRequestResult(True, "Please choose 1, 2, 3 or 4." + RESULTS_MENU)


def _handle_after_photos(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
    property_ids: list[str],
    choice: str,
) -> ImageRequestResult:
    selected_id = state.get("selected_property_id")
    if choice == "next":
        current_index = state.get("current_property_index")
        if not isinstance(current_index, int):
            current_index = -1
        for index in range(current_index + 1, len(property_ids)):
            record = _eligible_property(db, property_ids[index])
            if record is not None:
                return _start_photo_delivery(db, session, state, index, record)
        return ImageRequestResult(True, "There is no next Approved and Available property in these results." + AFTER_PHOTOS_MENU)

    if choice == "again":
        if not selected_id:
            return ImageRequestResult(True, "Choose a property from your latest results first." + RESULTS_MENU)
        selected = _resolve_selected_id(db, property_ids, selected_id)
        if selected is None:
            return ImageRequestResult(True, "That property is no longer Approved and Available. Choose 3 to search again or 4 for the main menu.")
        index, record = selected
        return _start_photo_delivery(db, session, state, index, record, photo_offset=0)

    if choice == "more":
        if not selected_id:
            return ImageRequestResult(True, "Choose a property from your latest results first." + RESULTS_MENU)
        offset = state.get("photo_offset", 0)
        offset = offset if isinstance(offset, int) and offset >= 0 else 0
        return ImageRequestResult(True, "Loading the next photos…", selected_id, offset)

    if choice == "search":
        return _begin_search(db, session)
    if choice == "menu":
        return _return_to_main_menu(db, session)
    if choice == "photos":
        if selected_id:
            selected = _resolve_selected_id(db, property_ids, selected_id)
            if selected is not None:
                index, record = selected
                return _start_photo_delivery(db, session, state, index, record, photo_offset=0)
        available = _available_results(db, property_ids)
        if len(available) == 1:
            index, record = available[0]
            return _start_photo_delivery(db, session, state, index, record)
        if available:
            state["property_selection_pending"] = "photos"
            _save_state(db, session, state)
            return ImageRequestResult(True, _selection_prompt(available, "photos"))
        return ImageRequestResult(True, "None of your latest results is still Approved and Available. Choose 3 to search again or 4 for the main menu.")

    return ImageRequestResult(True, "Please choose 1, 2, 3 or 4, or send MORE for the next photo batch." + AFTER_PHOTOS_MENU)


def _handle_pending_selection(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
    answer: str,
    pending: str,
) -> ImageRequestResult:
    property_ids = _property_ids(state)
    selected = _resolve_result(db, property_ids, answer)
    if selected is None:
        available = _available_results(db, property_ids)
        return ImageRequestResult(
            True,
            "I couldn't match that choice to a current result. Reply with the displayed number or its PROP reference.\n"
            + _selection_prompt(available, pending),
        )
    index, record = selected
    state.pop("property_selection_pending", None)
    if pending == "details":
        state["selected_property_id"] = record.property_id
        state["current_property_index"] = index
        state["result_menu_stage"] = "results"
        state["photo_offset"] = 0
        _save_state(db, session, state)
        return ImageRequestResult(True, _property_card(record, index) + RESULTS_MENU)
    return _start_photo_delivery(db, session, state, index, record)


def _start_photo_delivery(
    db: Session,
    session: AccountRegistrationSession,
    state: dict,
    index: int,
    record: Property,
    *,
    photo_offset: int = 0,
) -> ImageRequestResult:
    state["selected_property_id"] = record.property_id
    state["current_property_index"] = index
    state["result_menu_stage"] = "after_photos"
    state["property_selection_pending"] = None
    state["photo_offset"] = photo_offset
    _save_state(db, session, state)
    return ImageRequestResult(
        True,
        f"Preparing photos for {record.property_code}…",
        record.property_id,
        photo_offset,
    )


def _resolve_result(
    db: Session,
    property_ids: list[str],
    token: str,
) -> tuple[int, Property] | None:
    value = (token or "").strip()
    code = PROPERTY_CODE.fullmatch(value)
    if code:
        record = db.scalar(
            select(Property).where(
                Property.property_code == code.group(0).upper(),
                Property.property_id.in_(property_ids),
                *renter_eligibility_criteria(),
            )
        )
        if record is None:
            return None
        return property_ids.index(record.property_id), record

    if not value.isdecimal():
        return None
    index = int(value) - 1
    if index < 0 or index >= len(property_ids):
        return None
    record = _eligible_property(db, property_ids[index])
    return (index, record) if record is not None else None


def _resolve_selected_id(
    db: Session,
    property_ids: list[str],
    property_id: str,
) -> tuple[int, Property] | None:
    try:
        index = property_ids.index(property_id)
    except ValueError:
        return None
    record = _eligible_property(db, property_id)
    return (index, record) if record is not None else None


def _available_results(db: Session, property_ids: list[str]) -> list[tuple[int, Property]]:
    available = []
    for index, property_id in enumerate(property_ids):
        record = _eligible_property(db, property_id)
        if record is not None:
            available.append((index, record))
    return available


def _eligible_property(db: Session, property_id: str) -> Property | None:
    return db.scalar(
        select(Property).where(
            Property.property_id == property_id,
            *renter_eligibility_criteria(),
        )
    )


def is_property_publicly_available(db: Session, property_id: str) -> bool:
    """Keep the legacy helper name while enforcing full renter eligibility."""
    return is_renter_eligible(db, property_id)


def load_property_photo_batch(
    db: Session,
    property_id: str,
    *,
    offset: int = 0,
) -> PropertyPhotoBatch:
    """Read valid, unique public images in stable creation-time/image-ID order."""
    record = _eligible_property(db, property_id)
    if record is None:
        return PropertyPhotoBatch(False)

    image_records = db.scalars(
        select(PropertyImage)
        .where(PropertyImage.property_id == property_id)
        .order_by(PropertyImage.created_at.asc(), PropertyImage.image_id.asc())
    ).all()
    candidates: list[tuple[str, bytes, str]] = []
    seen_hashes: set[str] = set()
    skipped = 0
    image_mimes = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}

    for image_record in image_records:
        try:
            stored_path = Path(image_record.image_url)
            path = (
                stored_path.resolve(strict=True)
                if stored_path.is_absolute()
                else (PROJECT_ROOT / stored_path).resolve(strict=True)
            )
            if not path.is_relative_to(IMAGE_ROOT) or not path.is_file():
                skipped += 1
                continue
            if path.stat().st_size <= 0 or path.stat().st_size > MAX_PHOTO_BYTES:
                skipped += 1
                continue
            content = path.read_bytes()
            with Image.open(path) as source:
                image_format = source.format
                source.verify()
            mime_type = image_mimes.get(image_format or "")
            if mime_type is None:
                skipped += 1
                continue
            with Image.open(path) as decoded:
                decoded.load()
            digest = hashlib.sha256(content).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            candidates.append((image_record.image_id, content, mime_type))
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            skipped += 1

    total = len(candidates)
    safe_offset = min(max(offset, 0), total)
    selected = candidates[safe_offset : safe_offset + MAX_PHOTOS_PER_BATCH]
    photos = tuple(
        PropertyPhoto(
            image_id=image_id,
            content=content,
            mime_type=mime_type,
            caption=f"{record.property_code} — {record.address} (Photo {safe_offset + i} of {total})",
        )
        for i, (image_id, content, mime_type) in enumerate(selected, start=1)
    )
    return PropertyPhotoBatch(
        True,
        record.property_code,
        record.address,
        photos,
        safe_offset,
        total,
        skipped,
    )


def record_photo_delivery(
    db: Session,
    phone: str,
    property_id: str,
    *,
    offset: int,
    sent_count: int,
    total: int,
) -> None:
    session = db.scalar(
        select(AccountRegistrationSession).where(
            AccountRegistrationSession.phone_number == phone
        )
    )
    if session is None:
        return
    state = _read_state(session)
    if state.get("selected_property_id") != property_id:
        return
    state["photo_offset"] = min(max(offset + sent_count, 0), total)
    state["photo_total"] = total
    _save_state(db, session, state)


def photo_delivery_reply(
    batch: PropertyPhotoBatch,
    *,
    sent_count: int,
    failed: bool = False,
    became_unavailable: bool = False,
) -> str:
    if became_unavailable:
        return (
            f"{batch.property_code} is no longer Approved and Available. "
            "I stopped sending its photos. Choose 3 to search again or 4 for the main menu."
        )
    if sent_count:
        message = f"Sent {sent_count} photo(s) for {batch.property_code} — {batch.address}."
    elif failed:
        message = f"I couldn't send the photos for {batch.property_code} right now. Your selection is saved."
    elif batch.total == 0:
        message = f"{batch.property_code} has no readable property photos available right now."
    else:
        message = f"There are no more photos for {batch.property_code} in this batch."
    if failed and sent_count:
        message += " One photo could not be sent; your place in the photo list is saved."
    elif batch.skipped_files:
        message += " Some stored photo files were missing or unreadable and were skipped."
    if batch.offset + sent_count < batch.total and not became_unavailable:
        message += " Send MORE to receive the next set of photos."
    if not became_unavailable:
        message += f"\n\nAre you interested in {batch.property_code}? Reply YES to request an introduction."
    return message + AFTER_PHOTOS_MENU


def _selection_prompt(available: list[tuple[int, Property]], purpose: str) -> str:
    if not available:
        return "No current Approved and Available results remain. Choose 3 to search again or 4 for the main menu."
    lines = [
        "Which property would you like to "
        + ("view photos for?" if purpose == "photos" else "open?")
        + " Reply with its displayed number or PROP reference:"
    ]
    for index, record in available:
        lines.append(f"{index + 1}. {record.property_code} — {record.address}")
    return "\n".join(lines)


def _property_card(record: Property, index: int) -> str:
    lines = [
        f"{index + 1}. {record.property_code}\n"
        f"Address: {record.address}\n"
        f"Location: {record.location}\n"
        f"Rent: ₦{record.rent_amount:,.2f} per {record.rent_period}\n"
        f"Type: {record.property_type}\n"
        f"Bedrooms: {record.bedrooms}"
    ]
    if record.facilities:
        lines.append(f"Facilities: {record.facilities[:240]}")
    if record.description:
        lines.append(f"Description: {record.description[:240]}")
    lines.append(f"Are you interested? Reply YES to request an introduction for {record.property_code}.")
    return "\n".join(lines)


def _normalize_choice(answer: str, *, after_photos: bool = False) -> str | None:
    value = re.sub(r"\s+", " ", answer.casefold()).strip()
    if value in {"1", "photos", "view photos", "view property photos", "show photos", "show pictures"}:
        return "next" if after_photos and value == "1" else "photos"
    if value == "2":
        return "again" if after_photos else "browse"
    if value in {"another property", "view another property", "browse properties"}:
        return "browse"
    if value in {"3", "search", "new search", "search again", "search with different preferences", "different preferences"}:
        return "search"
    if value in {"4", "menu", "main menu", "return to main menu"}:
        return "menu"
    if value in {"more", "next photos", "more photos"}:
        return "more"
    if value in {"next", "next property", "view next property"}:
        return "next"
    if value in {"same", "again", "view these photos again", "view same photos again"}:
        return "again"
    return None


def _begin_search(db: Session, session: AccountRegistrationSession) -> ImageRequestResult:
    session.current_step = "renter_location"
    session.collected_data = "{}"
    db.commit()
    return ImageRequestResult(
        True,
        "Which area or neighbourhood are you looking in? You can also describe your preferences in one message.",
    )


def _return_to_main_menu(db: Session, session: AccountRegistrationSession) -> ImageRequestResult:
    reply = handle_navigation_command(
        db,
        session.phone_number,
        session.whatsapp_chat_id or f"{session.phone_number}@c.us",
        "Menu",
    )
    return ImageRequestResult(True, reply or "Welcome to RentalVerify. Reply 1 to search for a property.")


def _save_state(db: Session, session: AccountRegistrationSession, state: dict) -> None:
    session.current_step = "menu"
    session.collected_data = json.dumps(state, ensure_ascii=False)
    db.commit()


def _read_state(session: AccountRegistrationSession) -> dict:
    try:
        state = json.loads(session.collected_data or "{}")
        return state if isinstance(state, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _property_ids(state: dict) -> list[str]:
    values = state.get("last_search_property_ids")
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        if isinstance(value, str) and value and value not in result:
            result.append(value)
    return result
