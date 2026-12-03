"""Private document OCR, perceptual duplicate checks, and admin summaries."""

from __future__ import annotations

import base64
import io
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import imagehash
import requests
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AccountDocument,
    Property,
    PropertyImage,
    PropertyVerificationCheck,
    SupportingDocument,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
UPLOAD_ROOT = (PROJECT_ROOT / "uploads").resolve()
GEMINI_API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_OCR_TEXT_CHARS = 8_000
DUPLICATE_HASH_THRESHOLD = 10
DOCUMENT_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/webp",
}


@dataclass(frozen=True)
class OCRResult:
    """OCR outcome that distinguishes empty text from unavailable OCR."""

    status: str
    text: str = ""
    details: str = ""


def extract_document_text(
    document_bytes: bytes,
    mime_type: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> OCRResult:
    """Ask the configured Gemini vision model to transcribe one document."""
    api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
    model = (
        model
        if model is not None
        else os.getenv("GEMINI_OCR_MODEL", "").strip()
        or os.getenv("GEMINI_MODEL", "").strip()
    )
    if not api_key or not model:
        return OCRResult(
            "Unavailable",
            details=(
                "OCR unavailable: configure GEMINI_API_KEY and "
                "GEMINI_OCR_MODEL or GEMINI_MODEL. No text was extracted."
            ),
        )

    model = model.removeprefix("models/").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", model):
        return OCRResult(
            "Unavailable",
            details="OCR unavailable: the configured Gemini model name is invalid. No text was extracted.",
        )

    mime_type = (mime_type or "").split(";", 1)[0].strip().casefold()
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in DOCUMENT_MIME_TYPES:
        return OCRResult(
            "Unavailable",
            details="OCR unavailable: this document type is not supported. No text was extracted.",
        )
    if not document_bytes:
        return OCRResult(
            "No Readable Text",
            details="No text was extracted because the document file is empty.",
        )
    if len(document_bytes) > MAX_DOCUMENT_BYTES:
        return OCRResult(
            "Unavailable",
            details="OCR unavailable: the document exceeds the 10 MB processing limit. No text was extracted.",
        )

    prompt = (
        "Transcribe only text that is visibly present in this identity or "
        "property document. Preserve the wording and line order. Do not infer "
        "hidden or unreadable values, identify people from their appearance, "
        "assess authenticity, or decide ownership. If no text is readable, output exactly "
        "NO_READABLE_TEXT."
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(document_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 2048,
        },
    }

    try:
        response = requests.post(
            f"{GEMINI_API_ROOT}/{quote(model, safe='._-')}:generateContent",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=(5, 60),
        )
        response.raise_for_status()
        response_body = response.json()
        candidates = response_body.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts") or []
        extracted = "\n".join(
            part.get("text", "").strip()
            for part in parts
            if isinstance(part, dict) and part.get("text", "").strip()
        ).strip()
    except Exception:
        # Do not include the request, document, API response, or key in logs or errors.
        return OCRResult(
            "Unavailable",
            details="OCR unavailable: Gemini could not process this document. No text was extracted.",
        )

    if not extracted or extracted.casefold() == "no_readable_text":
        return OCRResult(
            "No Readable Text",
            details="Gemini did not identify readable text in this document.",
        )

    return OCRResult(
        "Text Extracted",
        text=extracted[:MAX_OCR_TEXT_CHARS],
        details="OCR text is extracted content only; it does not prove authenticity or ownership.",
    )


def perceptual_hash(document_bytes: bytes) -> str:
    """Return a Pillow/imagehash perceptual hash for an image byte string."""
    with Image.open(io.BytesIO(document_bytes)) as image:
        return str(imagehash.phash(image.convert("RGB")))


def record_image_verification(
    db: Session,
    image_record: PropertyImage,
) -> PropertyVerificationCheck:
    """Compare a newly saved image with photos from other properties."""
    new_hash = image_record.perceptual_hash or ""
    try:
        candidate_hash = imagehash.hex_to_hash(new_hash)
    except (TypeError, ValueError):
        candidate_hash = None
    if candidate_hash is None:
        check = PropertyVerificationCheck(
            property_id=image_record.property_id,
            check_type="Duplicate Image",
            check_result="Unavailable",
            check_details=f"image_id={image_record.image_id}; perceptual hash unavailable; duplicate comparison could not run.",
        )
        db.add(check)
        return check
    previous_images = db.scalars(
        select(PropertyImage).where(
            PropertyImage.image_id != image_record.image_id,
        )
    ).all()

    matches: list[tuple[str, int]] = []
    unavailable_images: list[str] = []
    for previous in previous_images:
        previous_hash = previous.perceptual_hash
        try:
            parsed_previous_hash = imagehash.hex_to_hash(previous_hash) if previous_hash else None
        except (TypeError, ValueError):
            parsed_previous_hash = None
        if parsed_previous_hash is None:
            old_bytes = _read_property_image(previous.image_url)
            if old_bytes is None:
                unavailable_images.append(previous.image_id)
                continue
            try:
                previous_hash = perceptual_hash(old_bytes)
                parsed_previous_hash = imagehash.hex_to_hash(previous_hash)
            except Exception:
                unavailable_images.append(previous.image_id)
                continue
            previous.perceptual_hash = previous_hash

        distance = candidate_hash - parsed_previous_hash
        if distance <= DUPLICATE_HASH_THRESHOLD:
            other_property = db.get(Property, previous.property_id)
            if other_property is not None:
                matches.append((f"{other_property.property_code} image {previous.image_id}", distance))

    matches.sort(key=lambda item: (item[1], item[0]))
    if matches:
        result = "Possible Duplicate"
        match_details = "; ".join(
            f"{code} (perceptual distance {distance})"
            for code, distance in matches[:5]
        )
        details = (
            f"image_id={image_record.image_id}; possible matches: {match_details}. "
            f"Threshold: {DUPLICATE_HASH_THRESHOLD}. Compare photos manually; "
            "this warning does not reject the property."
        )
    elif unavailable_images:
        result = "Unavailable"
        details = (
            f"image_id={image_record.image_id}; comparison incomplete for {len(unavailable_images)} existing image(s); "
            f"no claim of uniqueness can be made. Threshold: {DUPLICATE_HASH_THRESHOLD}."
        )
    else:
        result = "No Duplicate"
        details = (
            f"image_id={image_record.image_id}; no matching image was found "
            f"in other properties at perceptual distance {DUPLICATE_HASH_THRESHOLD} or less."
        )

    check = PropertyVerificationCheck(
        property_id=image_record.property_id,
        check_type="Duplicate Image",
        check_result=result,
        check_details=details,
    )
    db.add(check)
    return check


def build_ai_verification_summary(
    property_record: Property,
    checks: list[PropertyVerificationCheck],
    *,
    has_identity_document: bool,
    has_ownership_document: bool,
) -> str:
    """Create a restrained, administrator-readable summary from saved checks."""
    missing_fields = []
    for label, value in (
        ("address", property_record.address),
        ("location", property_record.location),
        ("rent amount", property_record.rent_amount),
        ("rent period", property_record.rent_period),
        ("property type", property_record.property_type),
        ("bedroom count", property_record.bedrooms),
    ):
        if value is None or (isinstance(value, str) and not value.strip()):
            missing_fields.append(label)
    if property_record.rent_amount is not None and property_record.rent_amount <= 0:
        missing_fields.append("positive rent amount")
    if property_record.bedrooms is not None and property_record.bedrooms < 0:
        missing_fields.append("valid bedroom count")

    duplicate_checks = [
        check
        for check in checks
        if check.check_type == "Duplicate Image"
        and check.check_result == "Possible Duplicate"
    ]
    ocr_checks = [check for check in checks if check.check_type == "Document OCR"]
    extracted_checks = [
        check for check in ocr_checks if check.check_result == "Text Extracted"
    ]
    unavailable_ocr = [
        check
        for check in ocr_checks
        if "OCR unavailable:" in (check.check_details or "")
        or "Document unavailable:" in (check.check_details or "")
    ]

    concerns = []
    if duplicate_checks:
        concerns.extend(
            check.check_details or "Possible duplicate image requires manual comparison."
            for check in duplicate_checks
        )
    for check in ocr_checks:
        details = (check.check_details or "").casefold()
        if "document review status: rejected" in details:
            concerns.append(
                "An associated account document is marked Rejected; review it before relying on its extracted text."
            )
        elif "document review status: pending" in details:
            concerns.append(
                "An associated account document is still Pending review; OCR does not accept the document."
            )
    if missing_fields:
        concerns.append("Missing or invalid listing information: " + ", ".join(missing_fields) + ".")

    normalized_address = _normalized_text(property_record.address or "")
    if normalized_address:
        for check in extracted_checks:
            details = check.check_details or ""
            is_ownership_record = "source=property:" in details or (
                "source=account:" in details
                and any(
                    label in details.casefold()
                    for label in ("ownership proof", "agent mandate")
                )
            )
            extracted_text = details.partition("\n")[2]
            if is_ownership_record and extracted_text:
                if normalized_address not in _normalized_text(extracted_text):
                    concerns.append(
                        "The listing address was not found verbatim in extracted "
                        "ownership-document text. Different formatting can cause "
                        "this; compare the original manually."
                    )
                    break

    unavailable = []
    if not has_identity_document:
        unavailable.append("No identity document is on file for the applicant.")
    if not has_ownership_document:
        unavailable.append("No property ownership document is linked to this listing.")
    for check in unavailable_ocr:
        unavailable.append(check.check_details or "OCR was unavailable; no text was extracted.")

    extracted = []
    for check in extracted_checks:
        label = _source_label(check.check_details or "")
        extracted.append(f"{label}: text was extracted; see the Document OCR record below.")
    if not extracted and ocr_checks and not unavailable_ocr:
        extracted.append("No readable text was extracted from the stored documents.")
    if not extracted and not ocr_checks:
        extracted.append("No document text has been extracted.")

    image_count = len(property_record.images)
    lines = [
        "Verified facts (RentalVerify records)",
        (
            f"- The listing records {property_record.address or 'no address'}, "
            f"{property_record.location or 'no location'}, "
            f"{property_record.property_type or 'no property type'}, "
            f"{property_record.bedrooms if property_record.bedrooms is not None else 'no bedroom count'} "
            f"bedroom(s), and {image_count} photo(s)."
        ),
        "- Document OCR and image matching do not verify identity, authenticity, or ownership.",
        "",
        "Extracted text (OCR only)",
    ]
    lines.extend(f"- {item}" for item in extracted)
    lines.extend(["", "Possible concerns"])
    lines.extend(f"- {item}" for item in concerns)
    if not concerns:
        lines.append("- No duplicate-image warning or missing required listing field was recorded.")
    lines.extend(["", "Unavailable evidence"])
    lines.extend(f"- {item}" for item in unavailable)
    if not unavailable:
        lines.append("- No required evidence was marked unavailable; document authenticity is still unverified.")
    lines.extend(
        [
            "",
            "Recommended manual verification",
            "- Compare extracted names and property details with the applicant and listing.",
            "- Inspect original identity and ownership documents and independently confirm ownership.",
            "- Compare any possible duplicate photos manually. Only an administrator decides the listing outcome.",
        ]
    )
    return "\n".join(lines)


def verify_property(db: Session, property_id: str) -> str | None:
    """OCR stored documents, refresh an admin summary, and leave status unchanged."""
    property_record = db.get(Property, property_id)
    if property_record is None:
        return None

    account_documents = db.scalars(
        select(AccountDocument).where(
            AccountDocument.user_id == property_record.submitter_id,
            AccountDocument.document_type.in_(
                ("Identity Document", "Ownership Proof", "Agent Mandate")
            ),
        )
    ).all()
    ownership_documents = db.scalars(
        select(SupportingDocument).where(
            SupportingDocument.property_id == property_record.property_id
        )
    ).all()

    has_identity_document = any(
        document.document_type == "Identity Document"
        for document in account_documents
    )
    has_ownership_document = bool(ownership_documents) or any(
        document.document_type == "Ownership Proof"
        for document in account_documents
    )

    sources = []
    for document in account_documents:
        sources.append(
            (
                "account",
                document.document_id,
                document.document_type,
                document.file_path,
                document.mime_type,
                document.review_status,
            )
        )
    for document in ownership_documents:
        sources.append(
            (
                "property",
                document.document_id,
                document.document_type,
                document.document_url,
                None,
                None,
            )
        )

    existing_checks = db.scalars(
        select(PropertyVerificationCheck).where(
            PropertyVerificationCheck.property_id == property_record.property_id,
            PropertyVerificationCheck.check_type == "Document OCR",
        )
    ).all()

    for (
        source_kind,
        source_id,
        document_type,
        stored_path,
        stored_mime,
        review_status,
    ) in sources:
        marker = f"source={source_kind}:{source_id}"
        existing = next(
            (check for check in existing_checks if marker in (check.check_details or "")),
            None,
        )
        if existing is not None and not any(
            fragment in (existing.check_details or "")
            for fragment in ("OCR unavailable:", "Document unavailable:")
        ):
            continue

        label = f"{document_type} document"
        if review_status:
            label += f" (document review status: {review_status})"
        document_bytes, mime_type, file_error = _read_document(
            stored_path,
            stored_mime,
        )
        if file_error:
            result = OCRResult(
                "Unavailable",
                details=f"Document unavailable: {file_error} No text was extracted.",
            )
        else:
            result = extract_document_text(document_bytes, mime_type)

        # Keep the existing database enum/check constraint. The precise
        # Unavailable outcome remains in details and is surfaced separately
        # in the administrator summary.
        status = (
            "Text Extracted"
            if result.status == "Text Extracted"
            else "No Readable Text"
        )
        detail_text = result.text if result.text else result.details
        check_details = (
            f"{marker}; source: {label}; {status}; "
            f"OCR outcome: {result.status}.\n{detail_text}"
        )
        if existing is None:
            existing = PropertyVerificationCheck(
                property_id=property_record.property_id,
                check_type="Document OCR",
                check_result=status,
                check_details=check_details,
            )
            db.add(existing)
            existing_checks.append(existing)
        else:
            existing.check_result = status
            existing.check_details = check_details

    db.flush()
    all_checks = db.scalars(
        select(PropertyVerificationCheck).where(
            PropertyVerificationCheck.property_id == property_record.property_id
        )
    ).all()
    summary = build_ai_verification_summary(
        property_record,
        all_checks,
        has_identity_document=has_identity_document,
        has_ownership_document=has_ownership_document,
    )
    property_record.ai_verification_summary = summary
    db.commit()
    return summary


def _read_document(
    stored_path: str,
    stored_mime: str | None,
) -> tuple[bytes | None, str | None, str | None]:
    try:
        candidate = Path(stored_path)
        sample_document_root = (PROJECT_ROOT / "sample" / "documents").resolve()
        file_path = (
            candidate.resolve()
            if candidate.is_absolute()
            else (PROJECT_ROOT / candidate).resolve()
        )
        is_allowed_path = file_path.is_relative_to(UPLOAD_ROOT) or file_path.is_relative_to(
            sample_document_root
        )
    except (OSError, ValueError):
        return None, None, "the stored path is invalid."
    if not is_allowed_path:
        return None, None, "the stored path is outside the approved document folders."
    if not file_path.is_file():
        return None, None, "the stored document file could not be found."
    try:
        if file_path.stat().st_size > MAX_DOCUMENT_BYTES:
            return None, None, "the stored document exceeds the 10 MB processing limit."
        document_bytes = file_path.read_bytes()
    except OSError:
        return None, None, "the stored document could not be read."

    mime_type = (stored_mime or mimetypes.guess_type(file_path.name)[0] or "").split(";", 1)[0].casefold()
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in DOCUMENT_MIME_TYPES:
        return None, None, "the stored document type is not supported."
    return document_bytes, mime_type, None


def _read_property_image(image_url: str) -> bytes | None:
    try:
        candidate = Path(image_url)
        project_root = PROJECT_ROOT.resolve()
        upload_root = (project_root / "uploads" / "properties").resolve()
        sample_root = (project_root / "sample" / "property_images").resolve()
        file_path = (
            candidate.resolve()
            if candidate.is_absolute()
            else (project_root / candidate).resolve()
        )
        is_allowed_path = file_path.is_relative_to(upload_root) or file_path.is_relative_to(
            sample_root
        )
    except (OSError, ValueError):
        return None
    if not is_allowed_path or not file_path.is_file():
        return None
    try:
        return file_path.read_bytes()
    except OSError:
        return None


def _source_label(check_details: str) -> str:
    match = re.search(r"source: ([^;]+)", check_details)
    return match.group(1) if match else "Document"


def _normalized_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
