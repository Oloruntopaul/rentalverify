"""Administrator account, availability, and renter-interest pages."""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.database import PROJECT_ROOT
from app.models import (
    Property,
    PropertyDataReviewHistory,
    PropertyInterest,
    User,
)
from app.routes.auth import (
    AVAILABILITY_STATUSES,
    PROPERTY_STATUSES,
    csrf_token,
    format_naira,
    get_db,
    read_form,
    require_administrator,
    valid_csrf,
)
from app.services.property_eligibility import (
    DEMONSTRATION_PROPERTY_CODES,
    renter_visibility_reasons,
)


router = APIRouter()
templates = Jinja2Templates(directory=PROJECT_ROOT / "app" / "templates")
templates.env.filters["naira"] = format_naira
EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
DATA_REVIEW_STATUSES = ("Needs Data Review", "Ready for Listing")
RECORD_CLASSIFICATIONS = ("Unconfirmed", "Genuine", "Demonstration")


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=64
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


@router.get("/admin/administrators", name="admin_management")
async def admin_management(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    administrators = db.scalars(
        select(User)
        .where(User.user_role == "Administrator")
        .order_by(User.is_active.desc(), func.lower(User.full_name), User.email)
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="admin_management.html",
        context={
            "admin": admin,
            "administrators": administrators,
            "csrf_token": csrf_token(request),
            "notice": request.state.session.pop("admin_management_notice", None),
            "error": request.state.session.pop("admin_management_error", None),
            "active_page": "administrators",
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/admin/administrators", name="admin_create_administrator")
async def create_administrator(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")

    full_name = form.get("full_name", "").strip()
    email = form.get("email", "").strip().casefold()
    password = form.get("password", "")
    if not 2 <= len(full_name) <= 120:
        return _admin_form_error(request, db, admin, "Enter a full name between 2 and 120 characters.")
    if len(email) > 254 or not email.isascii() or not EMAIL_RE.fullmatch(email):
        return _admin_form_error(request, db, admin, "Enter a valid email address.")
    if not 12 <= len(password) <= 1024:
        return _admin_form_error(request, db, admin, "Use a password between 12 and 1,024 characters.")

    duplicate = db.scalar(
        select(User.user_id).where(
            User.user_role == "Administrator",
            func.lower(func.trim(User.email)) == email,
        ).limit(1)
    )
    if duplicate:
        return _admin_form_error(request, db, admin, "An administrator already uses that email address.")

    new_admin = User(
        full_name=full_name,
        email=email,
        # The existing shared User table requires a unique phone value. Admin
        # accounts do not use WhatsApp, so use a non-phone internal identifier.
        phone_number=f"admin-{uuid.uuid4()}",
        user_role="Administrator",
        account_status="Approved",
        password_hash=_hash_password(password),
        is_active=True,
        whatsapp_notifications_consent=False,
    )
    db.add(new_admin)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _admin_form_error(request, db, admin, "An administrator already uses that email address.")

    request.state.session["admin_management_notice"] = f"Administrator account created for {full_name}."
    return RedirectResponse("/admin/administrators", status_code=303)


def _admin_form_error(request: Request, db: Session, admin: User, message: str):
    administrators = db.scalars(
        select(User)
        .where(User.user_role == "Administrator")
        .order_by(User.is_active.desc(), func.lower(User.full_name), User.email)
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="admin_management.html",
        context={
            "admin": admin,
            "administrators": administrators,
            "csrf_token": csrf_token(request),
            "notice": None,
            "error": message,
            "active_page": "administrators",
        },
        status_code=400,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/admin/administrators/{user_id}/deactivate", name="admin_deactivate_administrator")
async def deactivate_administrator(
    user_id: str,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")
    if user_id == admin.user_id:
        request.state.session["admin_management_error"] = "You cannot deactivate the account you are currently using."
        return RedirectResponse("/admin/administrators", status_code=303)

    target = db.scalar(
        select(User).where(
            User.user_id == user_id,
            User.user_role == "Administrator",
        )
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Administrator not found.")
    if not target.is_active:
        request.state.session["admin_management_notice"] = "That administrator account is already inactive."
    else:
        target.is_active = False
        db.commit()
        request.state.session["admin_management_notice"] = f"{target.full_name}'s administrator account is inactive."
    return RedirectResponse("/admin/administrators", status_code=303)


@router.post("/admin/properties/{property_id}/availability", name="admin_property_availability")
async def update_property_availability(
    property_id: str,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")
    availability = form.get("availability_status", "")
    if availability not in AVAILABILITY_STATUSES:
        raise HTTPException(status_code=400, detail="Choose Available or Unavailable.")

    property_record = db.get(Property, property_id)
    if property_record is None:
        raise HTTPException(status_code=404, detail="Property not found.")
    if property_record.availability_status != availability:
        property_record.availability_status = availability
        db.commit()
        request.state.session["property_notice"] = (
            f"{property_record.property_code} is now {availability}."
        )
    else:
        request.state.session["property_notice"] = "The property already has that availability status."
    return RedirectResponse("/admin/properties", status_code=303)


@router.get("/admin/data-review", name="admin_property_data_review")
async def admin_property_data_review(
    request: Request,
    search: str = "",
    review_status: str = "Needs Data Review",
    classification: str = "",
    verification: str = "",
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Show all property information and its separate listing-readiness review."""
    search = search.strip()[:100]
    selected_review_status = (
        review_status if review_status in DATA_REVIEW_STATUSES else ""
    )
    selected_classification = (
        classification if classification in RECORD_CLASSIFICATIONS else ""
    )
    selected_verification = verification if verification in PROPERTY_STATUSES else ""

    statement = select(Property).options(
        selectinload(Property.images),
        selectinload(Property.supporting_documents),
        selectinload(Property.data_review_history).selectinload(
            PropertyDataReviewHistory.administrator
        ),
    )
    if search:
        statement = statement.where(
            Property.property_code.ilike(f"%{search}%")
            | Property.address.ilike(f"%{search}%")
            | Property.location.ilike(f"%{search}%")
        )
    if selected_review_status:
        statement = statement.where(
            Property.data_review_status == selected_review_status
        )
    if selected_classification:
        statement = statement.where(
            Property.record_classification == selected_classification
        )
    if selected_verification:
        statement = statement.where(Property.status == selected_verification)

    properties = db.scalars(
        statement.order_by(
            Property.data_review_status.asc(),
            Property.created_at.asc(),
            Property.property_code.asc(),
        )
    ).all()
    image_file_status = {
        image.image_id: _review_asset_exists(
            image.image_url,
            (PROJECT_ROOT / "uploads" / "properties", PROJECT_ROOT / "sample" / "property_images"),
        )
        for property_record in properties
        for image in property_record.images
    }
    document_file_status = {
        document.document_id: _review_asset_exists(
            document.document_url,
            (PROJECT_ROOT / "uploads" / "documents", PROJECT_ROOT / "sample" / "documents"),
        )
        for property_record in properties
        for document in property_record.supporting_documents
    }
    status_counts = {
        value: db.scalar(
            select(func.count()).select_from(Property).where(
                Property.data_review_status == value
            )
        ) or 0
        for value in DATA_REVIEW_STATUSES
    }

    return templates.TemplateResponse(
        request=request,
        name="data_review.html",
        context={
            "admin": admin,
            "properties": properties,
            "search": search,
            "selected_review_status": selected_review_status,
            "selected_classification": selected_classification,
            "selected_verification": selected_verification,
            "data_review_statuses": DATA_REVIEW_STATUSES,
            "record_classifications": RECORD_CLASSIFICATIONS,
            "property_statuses": PROPERTY_STATUSES,
            "image_file_status": image_file_status,
            "document_file_status": document_file_status,
            "demonstration_property_codes": DEMONSTRATION_PROPERTY_CODES,
            "visibility_reasons": {
                property_record.property_id: renter_visibility_reasons(property_record)
                for property_record in properties
            },
            "status_counts": status_counts,
            "csrf_token": csrf_token(request),
            "notice": request.state.session.pop("data_review_notice", None),
            "error": request.state.session.pop("data_review_error", None),
            "active_page": "data-review",
        },
        headers={"Cache-Control": "no-store"},
    )


def _review_asset_exists(relative_url: str, allowed_roots: tuple[Path, ...]) -> bool:
    stored_path = Path(relative_url)
    resolved = (
        stored_path.resolve()
        if stored_path.is_absolute()
        else (PROJECT_ROOT / stored_path).resolve()
    )
    safe_roots = tuple(path.resolve() for path in allowed_roots)
    return any(resolved.is_relative_to(root) for root in safe_roots) and resolved.is_file()


@router.post(
    "/admin/properties/{property_id}/data-review",
    name="admin_update_property_data_review",
)
async def update_property_data_review(
    property_id: str,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Atomically change data-review fields and append their administrator history."""
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")
    try:
        property_id = str(UUID(property_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Property not found.")

    property_record = db.get(Property, property_id)
    if property_record is None:
        raise HTTPException(status_code=404, detail="Property not found.")

    new_review_status = form.get("data_review_status", "")
    new_classification = form.get("record_classification", "")
    reason = form.get("reason", "").strip()
    if new_review_status not in DATA_REVIEW_STATUSES:
        raise HTTPException(status_code=400, detail="Choose a valid data-review status.")
    if new_classification not in RECORD_CLASSIFICATIONS:
        raise HTTPException(status_code=400, detail="Choose a valid record classification.")
    if not reason or len(reason) > 2000:
        raise HTTPException(
            status_code=400,
            detail="Enter a review reason between 1 and 2,000 characters.",
        )
    if (
        property_record.property_code in DEMONSTRATION_PROPERTY_CODES
        and new_classification != "Demonstration"
    ):
        raise HTTPException(
            status_code=400,
            detail="PROP-0001 through PROP-0006 are demonstration records and must remain classified as Demonstration.",
        )
    if new_review_status == "Ready for Listing" and property_record.status != "Approved":
        raise HTTPException(
            status_code=400,
            detail="A property must be Approved before it can be marked Ready for Listing.",
        )
    if new_review_status == "Ready for Listing" and new_classification != "Genuine":
        raise HTTPException(
            status_code=400,
            detail="Only a record classified as Genuine can be marked Ready for Listing.",
        )

    previous_review_status = property_record.data_review_status
    previous_classification = property_record.record_classification
    if (
        previous_review_status == new_review_status
        and previous_classification == new_classification
    ):
        request.state.session["data_review_notice"] = (
            f"{property_record.property_code} already has those data-review values."
        )
        return RedirectResponse("/admin/data-review", status_code=303)

    property_record.data_review_status = new_review_status
    property_record.record_classification = new_classification
    db.add(
        PropertyDataReviewHistory(
            property_id=property_record.property_id,
            previous_data_review_status=previous_review_status,
            new_data_review_status=new_review_status,
            previous_record_classification=previous_classification,
            new_record_classification=new_classification,
            administrator_id=admin.user_id,
            reason=reason,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="The data-review update could not be saved. No changes were kept.",
        ) from exc

    request.state.session["data_review_notice"] = (
        f"{property_record.property_code} data-review information was updated."
    )
    return RedirectResponse("/admin/data-review", status_code=303)


@router.get("/admin/interests", name="admin_property_interests")
async def admin_property_interests(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    interests = db.scalars(
        select(PropertyInterest)
        .options(
            selectinload(PropertyInterest.property),
            selectinload(PropertyInterest.renter),
            selectinload(PropertyInterest.contact_user),
        )
        .order_by(
            PropertyInterest.contact_requested.desc(),
            PropertyInterest.created_at.desc(),
        )
        .limit(250)
    ).all()
    pending_count = sum(
        1 for interest in interests
        if interest.contact_requested and interest.status == "Pending"
    )
    return templates.TemplateResponse(
        request=request,
        name="admin_interests.html",
        context={
            "admin": admin,
            "interests": interests,
            "pending_count": pending_count,
            "csrf_token": csrf_token(request),
            "active_page": "interests",
        },
        headers={"Cache-Control": "no-store"},
    )
