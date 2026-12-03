
"""OpenWA webhook receiver for RentalVerify."""

import base64
import asyncio
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.database import DATABASE_PATH, SessionLocal
from app.models import AccountRegistrationSession, ConversationSession, Property, PropertyImage, User, WhatsAppIdentity
from app.services.image_upload import UPLOAD_DIR
from app.services.document_upload import save_account_document
from app.services.openwa_service import send_whatsapp_message
from app.services.openwa_service import openwa_api_base_url, send_whatsapp_image
from app.services.property_image_viewing import (
    handle_image_request,
    is_property_publicly_available,
    load_property_photo_batch,
    photo_delivery_reply,
    record_photo_delivery,
)
from app.services.openwa_onboarding import WhatsAppOnboardingEngine
from app.services.property_interest import handle_interest_message
from app.services.whatsapp_conversation import WhatsAppConversationEngine
from app.services.whatsapp_navigation import (
    handle_navigation_command,
    navigation_command,
)
from app.services.phone_utils import normalize_phone_number as _normalize_phone, phone_representations
from app.services.account_detection import complete_pending_link


router = APIRouter()
logger = logging.getLogger(__name__)

WEBHOOK_SECRET = os.getenv("OPENWA_WEBHOOK_SECRET", "").strip()
_CHAT_MESSAGE_LOCKS: dict[str, asyncio.Lock] = {}

ALLOWED_ROLES = ("Landlord", "Agent")
LOOKUP_ROLES = ("Landlord", "Agent", "Administrator", "Tenant")

MAX_IMAGE_SIZE = 5 * 1024 * 1024
ALLOWED_IMAGE_MIMES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}
MAX_DOCUMENT_SIZE = 10 * 1024 * 1024
ALLOWED_DOCUMENT_MIMES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}


def get_db():
    """Provide a database session for one webhook request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def normalize_phone_number(value: str) -> str | None:
    """Normalize a sender using the project's Nigerian E.164 rules."""
    return _normalize_phone(value)


def decode_openwa_image(media: dict) -> bytes:
    """Decode and validate the Base64 image received from OpenWA."""
    mime_type = (media.get("mimetype") or "").split(";", 1)[0].lower()

    if mime_type not in ALLOWED_IMAGE_MIMES:
        raise ValueError("Only JPEG, PNG and WebP images are accepted.")

    encoded_data = media.get("data")

    if not isinstance(encoded_data, str) or not encoded_data.strip():
        raise ValueError("The image data is missing.")

    encoded_data = encoded_data.strip()

    # Support both plain Base64 and data-URI formatted Base64.
    if encoded_data.startswith("data:"):
        if "," not in encoded_data:
            raise ValueError("Invalid image data.")

        header, encoded_data = encoded_data.split(",", 1)

        if mime_type not in header.lower():
            raise ValueError("Image MIME type does not match its data.")

    # A 5 MB image requires approximately 6.67 MB of Base64.
    if len(encoded_data) > ((MAX_IMAGE_SIZE + 2) // 3) * 4 + 8:
        raise ValueError("Image must not exceed 5 MB.")

    try:
        image_bytes = base64.b64decode(
            encoded_data,
            validate=True,
        )
    except (binascii.Error, ValueError) as exc:
        raise ValueError("The image data could not be decoded.") from exc

    if not image_bytes:
        raise ValueError("The uploaded image is empty.")

    if len(image_bytes) > MAX_IMAGE_SIZE:
        raise ValueError("Image must not exceed 5 MB.")

    return image_bytes


def decode_openwa_document(media: dict) -> tuple[bytes, str]:
    mime_type = (media.get("mimetype") or "").split(";", 1)[0].strip().casefold()
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in ALLOWED_DOCUMENT_MIMES:
        raise ValueError("Send a PDF, JPEG, PNG or WebP document.")
    encoded = media.get("data")
    if not isinstance(encoded, str) or not encoded.strip():
        raise ValueError("The document data is missing.")
    encoded = encoded.strip()
    if encoded.startswith("data:"):
        if "," not in encoded:
            raise ValueError("Invalid document data.")
        _header, encoded = encoded.split(",", 1)
    if len(encoded) > ((MAX_DOCUMENT_SIZE + 2) // 3) * 4 + 8:
        raise ValueError("Documents must not exceed 10 MB.")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("The document data could not be decoded.") from exc
    return content, mime_type


def dedup_database_path() -> Path:
    """Keep OpenWA message tracking separate from the main database."""
    return DATABASE_PATH.with_name(
        f"{DATABASE_PATH.name}.openwa_dedup.sqlite3"
    )


def claim_message(message_key: str) -> bool:
    """Ensure an incoming OpenWA message is processed only once."""
    connection = sqlite3.connect(
        dedup_database_path(),
        timeout=30,
        isolation_level=None,
    )

    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_openwa_messages (
                message_key TEXT PRIMARY KEY NOT NULL,
                state TEXT NOT NULL,
                received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute("BEGIN IMMEDIATE")

        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO processed_openwa_messages
            (message_key, state)
            VALUES (?, 'processing')
            """,
            (message_key,),
        )

        claimed = cursor.rowcount == 1
        connection.commit()
        return claimed

    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def mark_message_processed(message_key: str) -> None:
    """Mark a message as processed."""
    connection = sqlite3.connect(
        dedup_database_path(),
        timeout=30,
    )

    try:
        connection.execute(
            """
            UPDATE processed_openwa_messages
            SET state = 'processed'
            WHERE message_key = ?
            """,
            (message_key,),
        )
        connection.commit()
    finally:
        connection.close()


def resolve_sender_phone(sender: str) -> str | None:
    """Resolve an OpenWA LID or WhatsApp chat ID to a phone number."""
    sender = (sender or "").strip()

    if not sender:
        return None

    if sender.endswith("@c.us"):
        return normalize_phone_number(sender.split("@", 1)[0])

    if sender.endswith("@lid"):
        base_url = openwa_api_base_url(os.getenv("OPENWA_BASE_URL", ""))
        session_id = os.getenv("OPENWA_SESSION_ID", "")
        api_key = os.getenv("OPENWA_API_KEY", "")

        if not base_url or not session_id or not api_key:
            return None

        contact_id = quote(sender, safe="")
        url = (
            f"{base_url}/sessions/{session_id}"
            f"/contacts/{contact_id}/phone"
        )

        response = requests.get(
            url,
            headers={"X-API-Key": api_key},
            timeout=15,
        )
        response.raise_for_status()

        result = response.json()
        return normalize_phone_number(result.get("phone", ""))

    return normalize_phone_number(sender)


def find_submitter(
    db: Session,
    phone_number: str,
) -> tuple[User | None, str]:
    """Find any account linked to the verified phone number.

    Uses an indexed ``IN`` query covering all common Nigerian phone
    representations rather than loading every user and normalising in Python.
    """
    normalized = _normalize_phone(phone_number)
    if normalized is None:
        return None, "not_found"

    possible = phone_representations(normalized)
    matches = db.scalars(
        select(User).where(
            User.user_role.in_(LOOKUP_ROLES),
            User.phone_number.in_(possible),
        )
    ).all()

    phone_identities = db.scalars(
        select(WhatsAppIdentity).where(
            WhatsAppIdentity.identity_type == "phone",
            WhatsAppIdentity.identity_value.in_(possible),
        )
    ).all()
    identity_user_ids = {identity.user_id for identity in phone_identities}

    if len(matches) > 1 or len(identity_user_ids) > 1:
        return None, "ambiguous"
    if matches and identity_user_ids and matches[0].user_id not in identity_user_ids:
        return None, "ambiguous"

    if matches:
        user = matches[0]
    elif identity_user_ids:
        user = db.get(User, next(iter(identity_user_ids)))
        if user is None:
            return None, "not_found"
    else:
        return None, "not_found"

    if not user.is_active:
        return user, "inactive"

    if user.user_role == "Administrator":
        return None, "administrator"

    if user.user_role == "Tenant":
        return user, "tenant"

    if user.user_role not in ALLOWED_ROLES:
        return None, "not_found"

    account_status = (
        user.account_status or "Pending"
    ).strip().casefold()

    if account_status == "pending":
        return user, "pending"

    if account_status == "rejected":
        return user, "rejected"

    if account_status != "approved":
        return user, "pending"

    return user, "approved"


async def send_reply(chat_id: str, message: str) -> None:
    """Send a WhatsApp reply through OpenWA."""
    await run_in_threadpool(
        send_whatsapp_message,
        chat_id,
        message,
    )


async def _receive_openwa_message_impl(
    request: Request,
    db: Session = Depends(get_db),
):
    """Receive OpenWA text and image messages."""

    if not WEBHOOK_SECRET:
        return JSONResponse(
            {"error": "OpenWA webhook secret is not configured"},
            status_code=503,
        )

    raw_body = await request.body()
    signature = request.headers.get("X-OpenWA-Signature", "")

    expected_signature = "sha256=" + hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(signature, expected_signature):
        return JSONResponse(
            {"error": "Invalid webhook signature"},
            status_code=401,
        )

    try:
        delivery = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(
            {"error": "Invalid JSON payload"},
            status_code=400,
        )

    if not isinstance(delivery, dict):
        return JSONResponse(
            {"error": "Invalid webhook payload"},
            status_code=400,
        )

    event = delivery.get("event")

    if event != "message.received":
        return {"status": "ignored", "event": event}

    data = delivery.get("data")
    message_key = delivery.get("idempotencyKey")

    if not isinstance(data, dict) or not message_key:
        return JSONResponse(
            {"error": "Incomplete webhook payload"},
            status_code=400,
        )

    if data.get("fromMe") is True or data.get("isGroup") is True:
        return {"status": "ignored"}

    sender = data.get("from", "")
    chat_id = data.get("chatId") or sender
    message_body = (data.get("body") or "").strip()
    message_type = (data.get("type") or "text").casefold()
    media = data.get("media")

    if not sender or not chat_id:
        return JSONResponse(
            {"error": "Sender could not be identified"},
            status_code=400,
        )

    try:
        first_delivery = claim_message(str(message_key))
    except sqlite3.Error:
        return JSONResponse(
            {"error": "Message processing is temporarily unavailable"},
            status_code=503,
        )

    if not first_delivery:
        return {
            "status": "duplicate",
            "message": "Already received",
        }

    try:
        # Identify and verify the sender before processing any content.
        phone_number = await run_in_threadpool(
            resolve_sender_phone,
            sender,
        )

        if not phone_number:
            await send_reply(
                chat_id,
                "I could not verify your WhatsApp phone number. "
                "Please contact RentalVerify for assistance.",
            )
            mark_message_processed(str(message_key))
            return {"status": "received"}

        submitter, account_status = find_submitter(db, phone_number)

        if message_type == "text":
            interest_reply = await run_in_threadpool(
                handle_interest_message,
                db,
                phone_number,
                message_body,
            )
            if interest_reply is not None:
                await send_reply(chat_id, interest_reply)
                mark_message_processed(str(message_key))
                return {"status": "processed"}

        image_request = handle_image_request(db, phone_number, message_body) if message_type == "text" else None
        if image_request is not None and image_request.handled:
            reply = image_request.reply
            if image_request.property_id:
                batch = load_property_photo_batch(
                    db,
                    image_request.property_id,
                    offset=image_request.photo_offset,
                )
                if not batch.is_available:
                    reply = (
                        "That property is no longer available to renters. "
                        "Choose 3 to search again or 4 for the main menu."
                    )
                else:
                    sent_count = 0
                    send_failed = False
                    became_unavailable = False
                    for photo in batch.photos:
                        if not is_property_publicly_available(
                            db, image_request.property_id
                        ):
                            became_unavailable = True
                            break
                        try:
                            await run_in_threadpool(
                                send_whatsapp_image,
                                chat_id,
                                photo.content,
                                photo.mime_type,
                                photo.caption,
                            )
                        except Exception:
                            send_failed = True
                            break
                        sent_count += 1
                    record_photo_delivery(
                        db,
                        phone_number,
                        image_request.property_id,
                        offset=batch.offset,
                        sent_count=sent_count,
                        total=batch.total,
                    )
                    reply = photo_delivery_reply(
                        batch,
                        sent_count=sent_count,
                        failed=send_failed,
                        became_unavailable=became_unavailable,
                    )
            await send_reply(chat_id, reply)
            mark_message_processed(str(message_key))
            return {"status": "processed"}

        document_caption_types = {
            "identity document": "Identity Document",
            "ownership proof": "Ownership Proof",
            "agent mandate": "Agent Mandate",
            "utility bill": "Utility bill",
        }
        property_upload_session = None
        registration_upload_session = None
        if submitter is not None and submitter.user_role in ALLOWED_ROLES:
            property_upload_session = db.scalar(
                select(ConversationSession).where(
                    ConversationSession.user_id == submitter.user_id,
                    ConversationSession.process_type == "Property submission",
                    ConversationSession.current_step.in_(("images", "documents", "resubmission_documents")),
                ).order_by(ConversationSession.updated_at.desc()).limit(1)
            )
            registration_upload_session = db.scalar(
                select(AccountRegistrationSession).where(
                    AccountRegistrationSession.phone_number == phone_number,
                    AccountRegistrationSession.current_step == "registration_document",
                )
            )
        is_document_upload = message_type == "document" or (
            message_type == "image"
            and (
                message_body.casefold() in document_caption_types
                or (property_upload_session is not None and property_upload_session.current_step == "documents")
                or registration_upload_session is not None
            )
        )

        if message_type == "text" and navigation_command(message_body):
            if navigation_command(message_body) == "menu" and account_status in {"tenant", "not_found"}:
                reply = await run_in_threadpool(
                    WhatsAppOnboardingEngine(db).handle_text,
                    phone_number,
                    chat_id,
                    message_body,
                    public_base_url=(os.getenv("PUBLIC_BASE_URL", "").strip() or os.getenv("BASE_URL", "").strip()),
                )
            else:
                reply = await run_in_threadpool(
                    handle_navigation_command,
                    db,
                    phone_number,
                    chat_id,
                    message_body,
                    user_id=submitter.user_id if submitter is not None else None,
                )

        elif is_document_upload and submitter is not None and submitter.user_role in ALLOWED_ROLES:
            document_type = document_caption_types.get(message_body.casefold())
            if document_type is None:
                reply = "Caption the file with Identity Document, Ownership Proof, Agent Mandate or Utility bill. During property uploads, use Ownership Proof, Agent Mandate or Utility bill; during registration, use Identity Document. Your upload stage remains open for retry."
            elif not isinstance(media, dict):
                reply = "I could not read the document. Please send it again as a PDF or image."
            else:
                try:
                    if message_type == "image":
                        document_bytes = decode_openwa_image(media)
                        document_mime = media.get("mimetype", "").split(";", 1)[0].casefold()
                    else:
                        document_bytes, document_mime = decode_openwa_document(media)
                    if property_upload_session is not None:
                        if document_type == "Identity Document":
                            reply = "Identity Document cannot be attached to an active property. Resend it captioned Ownership Proof, Agent Mandate or Utility bill. Your property upload remains open."
                        elif account_status == "approved":
                            reply = await run_in_threadpool(
                                WhatsAppConversationEngine(db).handle_document,
                                submitter.user_id,
                                document_type,
                                document_bytes,
                                document_mime,
                            )
                        else:
                            reply = "Only an approved Landlord or Agent can attach documents to a property."
                    elif document_type == "Identity Document" and (registration_upload_session is not None or account_status in {"pending", "approved"}):
                        save_account_document(
                            db,
                            submitter.user_id,
                            document_type,
                            document_bytes,
                            document_mime,
                            media.get("filename"),
                        )
                        reply = "Identity Document received and linked to your account for administrator review."
                    else:
                        reply = "This document type is not accepted at the current stage. Use Identity Document during registration, or Ownership Proof, Agent Mandate or Utility bill during an active property upload. Your session remains open for retry."
                except ValueError as exc:
                    reply = str(exc)

        elif message_type == "text" and message_body.strip().lower() == "link":
            # Complete a pending WhatsApp-link request stored in the previous
            # webhook request.  Uses the chat_id as the lookup key so that
            # only the same WhatsApp chat can complete its own pending request.
            link_result = await run_in_threadpool(
                complete_pending_link,
                chat_id,
                db,
            )
            reply = link_result["message"]
            # If linking succeeded, refresh submitter so the rest of this
            # request uses the now-linked user.
            if link_result["status"] == "linked":
                submitter, account_status = find_submitter(db, phone_number)

        elif account_status == "administrator":
            reply = (
                "Administrator accounts cannot submit properties. "
                "Please use an approved Landlord or Agent account."
            )

        elif account_status == "inactive":
            reply = (
                "This RentalVerify account is inactive. Please contact the administration team for assistance."
            )

        elif account_status == "tenant" and submitter is not None:
            onboarding = WhatsAppOnboardingEngine(db)
            reply = await run_in_threadpool(
                onboarding.handle_text,
                phone_number,
                chat_id,
                message_body,
                public_base_url=(os.getenv("PUBLIC_BASE_URL", "").strip() or os.getenv("BASE_URL", "").strip()),
            )

        elif account_status == "pending" and submitter is not None and db.scalar(
            select(AccountRegistrationSession.session_id).where(
                AccountRegistrationSession.phone_number == phone_number,
                AccountRegistrationSession.current_step == "registration_document",
            )
        ):
            onboarding = WhatsAppOnboardingEngine(db)
            reply = await run_in_threadpool(
                onboarding.handle_text,
                phone_number,
                chat_id,
                message_body,
            )

        elif account_status == "pending":
            reply = (
                "Your RentalVerify account is still awaiting approval. "
                "You will be able to submit properties once approved."
            )

        elif account_status == "rejected":
            onboarding = WhatsAppOnboardingEngine(db)
            reply = await run_in_threadpool(
                onboarding.handle_text,
                phone_number,
                chat_id,
                message_body,
            )

        elif account_status == "ambiguous":
            reply = (
                "I could not safely match this number to one RentalVerify account. "
                "Please contact the administration team for help."
            )

        elif account_status == "approved" and submitter is not None:
            engine = WhatsAppConversationEngine(db)
            registration_session = db.scalar(
                select(AccountRegistrationSession).where(
                    AccountRegistrationSession.phone_number == phone_number
                )
            )
            renter_session_active = bool(
                registration_session
                and registration_session.current_step.startswith("renter_")
            )
            renter_selected_from_menu = bool(
                registration_session
                and registration_session.current_step == "menu"
                and message_body == "1"
            )

            if message_type == "image":
                if not engine.has_active_image_upload(submitter.user_id):
                    reply = (
                        "There is no active property photo upload. "
                        "Start or continue a property submission before sending photos."
                    )
                elif not isinstance(media, dict):
                    reply = (
                        "I could not read the image you sent. "
                        "Please try sending it again."
                    )
                else:
                    try:
                        image_bytes = decode_openwa_image(media)

                        reply = await run_in_threadpool(
                            engine.handle_image,
                            submitter.user_id,
                            image_bytes,
                        )

                    except ValueError as exc:
                        reply = str(exc)

            elif message_type == "text" and message_body:
                if renter_session_active or renter_selected_from_menu:
                    onboarding = WhatsAppOnboardingEngine(db)
                    reply = await run_in_threadpool(
                        onboarding.handle_text,
                        phone_number,
                        chat_id,
                        message_body,
                        public_base_url=(
                            os.getenv("PUBLIC_BASE_URL", "").strip()
                            or os.getenv("BASE_URL", "").strip()
                        ),
                    )
                else:
                    if registration_session and registration_session.current_step == "menu":
                        registration_session.current_step = "cancelled"
                        registration_session.collected_data = "{}"
                        registration_session.updated_at = datetime.now(timezone.utc)
                        db.commit()
                    reply = await run_in_threadpool(
                        engine.handle_message,
                        submitter.user_id,
                        message_body,
                    )

            else:
                reply = (
                    "Please send your property details as text "
                    "or upload a JPEG, PNG or WebP property photo."
                )

        else:
            onboarding = WhatsAppOnboardingEngine(db)
            if message_type == "text":
                public_base_url = (
                    os.getenv("PUBLIC_BASE_URL", "").strip()
                    or os.getenv("BASE_URL", "").strip()
                )
                reply = await run_in_threadpool(
                    onboarding.handle_text,
                    phone_number,
                    chat_id,
                    message_body,
                    public_base_url=public_base_url,
                )
            else:
                # A first image still receives the welcome menu; later
                # onboarding steps remain text-only.
                registration_session = db.scalar(
                    select(AccountRegistrationSession).where(
                        AccountRegistrationSession.phone_number == phone_number
                    )
                )
                reply = await run_in_threadpool(
                    onboarding.handle_text,
                    phone_number,
                    chat_id,
                    "" if registration_session else message_body,
                    public_base_url=(
                        os.getenv("PUBLIC_BASE_URL", "").strip()
                        or os.getenv("BASE_URL", "").strip()
                    ),
                )
                if registration_session:
                    reply = "Please reply with a text answer so I can continue."

        await send_reply(chat_id, reply)
        mark_message_processed(str(message_key))

        return {"status": "processed"}

    except Exception:
        logger.exception('OpenWA webhook message processing failed')
        # Do not expose phone numbers, message contents or API secrets.
        try:
            mark_message_processed(str(message_key))
        except sqlite3.Error:
            pass

        return JSONResponse(
            {"error": "Message processing failed"},
            status_code=500,
        )


@router.post("/openwa/webhook")
async def receive_openwa_message(request: Request, db: Session = Depends(get_db)):
    """Serialize media and text events per chat so Done follows prior uploads."""
    try:
        payload = json.loads(await request.body())
        chat_id = (payload.get("data") or {}).get("chatId") or (payload.get("data") or {}).get("from")
    except (ValueError, AttributeError, TypeError):
        return await _receive_openwa_message_impl(request, db)
    if not isinstance(chat_id, str) or not chat_id:
        return await _receive_openwa_message_impl(request, db)
    lock = _CHAT_MESSAGE_LOCKS.setdefault(chat_id, asyncio.Lock())
    async with lock:
        return await _receive_openwa_message_impl(request, db)


@router.get("/property-images/{image_id}", name="public_property_image")
async def public_property_image(
    image_id: str,
    db: Session = Depends(get_db),
):
    """Serve a listing photo only while its property is publicly eligible."""
    image = db.get(PropertyImage, image_id)
    if image is None:
        return JSONResponse({"error": "Image not found"}, status_code=404)

    property_record = db.get(Property, image.property_id)
    if (
        property_record is None
        or not is_property_publicly_available(db, image.property_id)
    ):
        return JSONResponse({"error": "Image not found"}, status_code=404)

    storage_dir = UPLOAD_DIR.resolve()
    stored_path = Path(image.image_url)
    file_path = (
        stored_path.resolve()
        if stored_path.is_absolute()
        else (Path.cwd() / stored_path).resolve()
    )
    if not file_path.is_relative_to(storage_dir) or not file_path.is_file():
        return JSONResponse({"error": "Image not found"}, status_code=404)

    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    media_type = media_types.get(file_path.suffix.casefold())
    if media_type is None:
        return JSONResponse({"error": "Image not found"}, status_code=404)

    return FileResponse(
        path=file_path,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
        },
    )
