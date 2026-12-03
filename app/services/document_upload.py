"""Validated private storage for applicant and property documents."""

from __future__ import annotations

import uuid
import io
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from sqlalchemy.orm import Session

from app.database import PROJECT_ROOT
from app.models import AccountDocument, Property, SupportingDocument

DOCUMENT_ROOT = (PROJECT_ROOT / "uploads" / "documents").resolve()
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MIME_EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def save_document_bytes(data: bytes, mime_type: str) -> tuple[str, str]:
    """Validate a small PDF/image and store it under a random private name."""
    mime_type = (mime_type or "").split(";", 1)[0].strip().casefold()
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in MIME_EXTENSIONS:
        raise ValueError("Send a PDF, JPEG, PNG or WebP document.")
    if not data or len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("The document is empty or exceeds the 10 MB limit.")
    if mime_type == "application/pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("The PDF file could not be validated.")
    else:
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError
                image.verify()
        except Exception as exc:
            raise ValueError("The image file could not be validated.") from exc
    DOCUMENT_ROOT.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{MIME_EXTENSIONS[mime_type]}"
    path = DOCUMENT_ROOT / filename
    path.write_bytes(data)
    return f"uploads/documents/{filename}", mime_type


def save_account_document(
    db: Session,
    user_id: str,
    document_type: str,
    data: bytes,
    mime_type: str,
    original_filename: str | None = None,
) -> AccountDocument:
    if document_type not in {"Identity Document", "Ownership Proof", "Agent Mandate"}:
        raise ValueError("Choose Identity Document, Ownership Proof or Agent Mandate.")
    stored_path, normalized_mime = save_document_bytes(data, mime_type)
    record = AccountDocument(
        document_id=str(uuid.uuid4()),
        user_id=user_id,
        document_type=document_type,
        file_path=stored_path,
        original_filename=Path(original_filename or "document").name[:255],
        mime_type=normalized_mime,
        review_status="Pending",
        uploaded_at=datetime.now(timezone.utc),
    )
    try:
        db.add(record)
        db.commit()
    except Exception:
        db.rollback()
        (PROJECT_ROOT / stored_path).unlink(missing_ok=True)
        raise
    return record


def save_property_document(
    db: Session,
    property_id: str,
    document_type: str,
    data: bytes,
    mime_type: str,
) -> SupportingDocument:
    if document_type not in {"Ownership Proof", "Agent Mandate", "Utility bill"}:
        raise ValueError("Choose Ownership Proof, Agent Mandate or Utility bill.")
    property_record = db.get(Property, property_id)
    if property_record is None or property_record.status not in {
        "Pending",
        "More Information Required",
    }:
        raise ValueError("The property submission is no longer active.")
    stored_path, _ = save_document_bytes(data, mime_type)
    record = SupportingDocument(
        property_id=property_id,
        document_type=document_type,
        document_url=stored_path,
    )
    try:
        db.add(record)
        db.commit()
    except Exception:
        db.rollback()
        (PROJECT_ROOT / stored_path).unlink(missing_ok=True)
        raise
    return record
