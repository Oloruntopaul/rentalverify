"""Administrator login, session checks, and logout routes."""

from pathlib import Path
from decimal import Decimal
import secrets
import hashlib
import hmac
from urllib.parse import parse_qs
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from urllib.parse import parse_qs


from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.database import PROJECT_ROOT, SessionLocal
from app.models import (
    AccountDocument,
    AccountLifecycleAction,
    AccountReview,
    Property,
    PropertyImage,
    PropertyReview,
    SupportingDocument,
    User,
)
from app.services.account_lifecycle import reapplication_is_permitted
from app.services.openwa_service import send_whatsapp_message
from app.services.property_eligibility import renter_visibility_reasons
from starlette.concurrency import run_in_threadpool

router = APIRouter()
templates = Jinja2Templates(directory=PROJECT_ROOT / "app" / "templates")


def format_naira(amount: Decimal | None) -> str:
    """Format a stored amount in naira without hiding fractional values."""
    if amount is None:
        return "—"
    formatted = f"{amount:,.2f}"
    return formatted.rstrip("0").rstrip(".")


templates.env.filters["naira"] = format_naira

PROPERTY_STATUSES = ("Pending", "Approved", "Rejected", "More Information Required")
AVAILABILITY_STATUSES = ("Available", "Unavailable")


def get_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def load_property_detail(db: Session, property_id: str) -> Property | None:
    return db.scalar(
        select(Property)
        .where(Property.property_id == property_id)
        .options(
            selectinload(Property.images),
            selectinload(Property.supporting_documents),
            selectinload(Property.reviews).selectinload(PropertyReview.administrator),
            selectinload(Property.verification_checks),
            selectinload(Property.submitter),
        )
    )


def _has_required_submission_files(db: Session, property_id: str) -> bool:
    """Require at least one property photo and supporting document for review."""
    has_image = db.scalar(
        select(PropertyImage.image_id)
        .where(PropertyImage.property_id == property_id)
        .limit(1)
    )
    has_document = db.scalar(
        select(SupportingDocument.document_id)
        .where(SupportingDocument.property_id == property_id)
        .limit(1)
    )
    return has_image is not None and has_document is not None


def render_property_detail(
    request: Request,
    admin: User,
    property_record: Property,
    *,
    review_error: str | None = None,
    review_success: str | None = None,
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request=request,
        name="property_detail.html",
        context={
            "admin": admin,
            "property": property_record,
            "visibility_reasons": renter_visibility_reasons(property_record),
            "csrf_token": csrf_token(request),
            "review_error": review_error,
            "review_success": review_success,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def csrf_token(request: Request) -> str:
    token = request.state.session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        request.state.session["csrf_token"] = token
    return token


async def read_form(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return {}
    try:
        values = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True, max_num_fields=20)
        return {key: value[0] for key, value in values.items() if value}
    except (UnicodeDecodeError, ValueError):
        return {}


def valid_csrf(request: Request, submitted: str) -> bool:
    expected = request.state.session.get("csrf_token", "")
    return bool(expected and submitted and hmac.compare_digest(expected, submitted))


def verify_scrypt_password(password: str, stored_hash: str | None) -> bool:
    """Check the salted scrypt format written by scripts/seed.py."""
    if not stored_hash or len(password) > 1024:
        return False
    try:
        scheme, salt_hex, digest_hex = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        if len(salt) != 16 or len(expected) != 64:
            return False
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, UnicodeEncodeError):
        return False


async def require_administrator(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.state.session.get("admin_user_id")
    if not user_id:
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    user = db.scalar(
        select(User).where(
            User.user_id == user_id,
            User.user_role == "Administrator",
            User.is_active.is_(True),
        )
    )
    if user is None:
        request.state.session.clear()
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    return user


@router.get("/admin/login", name="admin_login")
async def login_page(request: Request):
    if request.state.session.get("admin_user_id"):
        return RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"csrf_token": csrf_token(request), "error": None},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/admin/login", name="admin_login_submit")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")

    email = form.get("email", "").strip()
    password = form.get("password", "")
    try:
        user = db.scalar(
            select(User).where(
                func.lower(func.trim(User.email)) == email.casefold(),
                User.user_role == "Administrator",
                User.is_active.is_(True),
            )
        )
    except SQLAlchemyError:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"csrf_token": csrf_token(request), "error": "Sign-in is temporarily unavailable. Please try again."},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    if user is None or not verify_scrypt_password(password, user.password_hash):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"csrf_token": csrf_token(request), "error": "The email or password is incorrect."},
            status_code=401,
            headers={"Cache-Control": "no-store"},
        )

    request.state.session.clear()
    request.state.session["admin_user_id"] = user.user_id
    request.state.session["csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin", name="admin_dashboard")
async def admin_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Show a read-only overview using the current property records."""
    counts = {
        "total": db.scalar(select(func.count()).select_from(Property)) or 0,
        "needs_data_review": db.scalar(
            select(func.count()).select_from(Property).where(
                Property.data_review_status == "Needs Data Review"
            )
        ) or 0,
        "ready_for_listing": db.scalar(
            select(func.count()).select_from(Property).where(
                Property.data_review_status == "Ready for Listing"
            )
        ) or 0,
    }
    counts.update({
        status.lower().replace(" ", "_"): db.scalar(
            select(func.count()).select_from(Property).where(Property.status == status)
        ) or 0
        for status in PROPERTY_STATUSES
    })
    status_breakdown = [
        {
            "label": label,
            "count": counts[key],
            "width": (counts[key] * 100 / counts["total"]) if counts["total"] else 0,
            "style": key,
        }
        for label, key in (
            ("Pending", "pending"),
            ("Approved", "approved"),
            ("Rejected", "rejected"),
            ("More Information Required", "more_information_required"),
        )
    ]
    recent_properties = db.scalars(
        select(Property)
        .order_by(Property.created_at.desc(), Property.property_code.asc())
        .limit(8)
    ).all()

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "admin": admin,
            "counts": counts,
            "status_breakdown": status_breakdown,
            "recent_properties": recent_properties,
            "csrf_token": csrf_token(request),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/properties", name="admin_properties")
async def admin_properties(
    request: Request,
    search: str = "",
    status: str = "",
    availability: str = "",
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """List properties with safe, database-backed search and filters."""
    search = search.strip()[:100]
    selected_status = status if status in PROPERTY_STATUSES else ""
    selected_availability = availability if availability in AVAILABILITY_STATUSES else ""

    statement = select(Property)
    if search:
        statement = statement.where(
            or_(
                Property.property_code.ilike(f"%{search}%"),
                Property.location.ilike(f"%{search}%"),
            )
        )
    if selected_status:
        statement = statement.where(Property.status == selected_status)
    if selected_availability:
        statement = statement.where(Property.availability_status == selected_availability)

    properties = db.scalars(
        statement.order_by(
            case((Property.status == "Pending", 0), else_=1),
            Property.created_at.desc(),
            Property.property_code.asc(),
        )
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="properties.html",
        context={
            "admin": admin,
            "properties": properties,
            "search": search,
            "selected_status": selected_status,
            "selected_availability": selected_availability,
            "property_statuses": PROPERTY_STATUSES,
            "availability_statuses": AVAILABILITY_STATUSES,
            "visibility_reasons": {
                property_record.property_id: renter_visibility_reasons(property_record)
                for property_record in properties
            },
            "csrf_token": csrf_token(request),
            "notice": request.state.session.pop("property_notice", None),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/reviews", name="admin_pending_reviews")
async def admin_pending_reviews(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Show only properties that are currently awaiting an administrator decision."""
    pending_properties = db.scalars(
        select(Property)
        .where(Property.status == "Pending")
        .where(
            select(PropertyImage.image_id)
            .where(PropertyImage.property_id == Property.property_id)
            .exists(),
            select(SupportingDocument.document_id)
            .where(SupportingDocument.property_id == Property.property_id)
            .exists(),
        )
        .options(selectinload(Property.submitter))
        .order_by(Property.created_at.asc(), Property.property_code.asc())
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="pending_reviews.html",
        context={
            "admin": admin,
            "properties": pending_properties,
            "csrf_token": csrf_token(request),
            "active_page": "reviews",
        },
        headers={"Cache-Control": "no-store"},
    )


def render_status_properties(
    request: Request,
    db: Session,
    admin: User,
    *,
    status_value: str,
    page_title: str,
    active_page: str,
    search: str,
    availability: str = "",
    property_type: str = "",
):
    search = search.strip()[:100]
    property_types = list(
        db.scalars(
            select(Property.property_type)
            .where(Property.status == status_value)
            .distinct()
            .order_by(Property.property_type.asc())
        ).all()
    )
    selected_property_type = property_type.strip()[:80]
    if selected_property_type not in property_types:
        selected_property_type = ""
    selected_availability = (
        availability if status_value == "Approved" and availability in AVAILABILITY_STATUSES else ""
    )
    total_count = db.scalar(
        select(func.count()).select_from(Property).where(Property.status == status_value)
    ) or 0

    statement = (
        select(Property)
        .where(Property.status == status_value)
        .options(selectinload(Property.submitter))
    )
    if search:
        statement = statement.where(
            or_(
                Property.property_code.ilike(f"%{search}%"),
                Property.location.ilike(f"%{search}%"),
                Property.address.ilike(f"%{search}%"),
                Property.property_type.ilike(f"%{search}%"),
            )
        )
    if selected_availability:
        statement = statement.where(Property.availability_status == selected_availability)
    if selected_property_type:
        statement = statement.where(Property.property_type == selected_property_type)

    properties = db.scalars(
        statement.order_by(Property.created_at.desc(), Property.property_code.asc())
    ).all()

    latest_rejection_comments: dict[str, str | None] = {}
    if status_value == "Rejected" and properties:
        property_ids = [item.property_id for item in properties]
        review_rows = db.execute(
            select(PropertyReview.property_id, PropertyReview.review_comment)
            .where(
                PropertyReview.property_id.in_(property_ids),
                PropertyReview.decision == "Rejected",
            )
            .order_by(PropertyReview.reviewed_at.desc(), PropertyReview.review_id.desc())
        ).all()
        for property_id, review_comment in review_rows:
            latest_rejection_comments.setdefault(property_id, review_comment)

    return templates.TemplateResponse(
        request=request,
        name="property_status_list.html",
        context={
            "admin": admin,
            "properties": properties,
            "search": search,
            "selected_availability": selected_availability,
            "availability_statuses": AVAILABILITY_STATUSES,
            "filter_availability": status_value == "Approved",
            "property_types": property_types,
            "selected_property_type": selected_property_type,
            "status_value": status_value,
            "page_title": page_title,
            "active_page": active_page,
            "page_url": f"/admin/{active_page}-properties",
            "total_count": total_count,
            "latest_rejection_comments": latest_rejection_comments,
            "csrf_token": csrf_token(request),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/approved-properties", name="admin_approved_properties")
async def admin_approved_properties(
    request: Request,
    search: str = "",
    availability: str = "",
    property_type: str = "",
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    return render_status_properties(
        request,
        db,
        admin,
        status_value="Approved",
        page_title="Approved Properties",
        active_page="approved",
        search=search,
        availability=availability,
        property_type=property_type,
    )


@router.get("/admin/rejected-properties", name="admin_rejected_properties")
async def admin_rejected_properties(
    request: Request,
    search: str = "",
    property_type: str = "",
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    return render_status_properties(
        request,
        db,
        admin,
        status_value="Rejected",
        page_title="Rejected Properties",
        active_page="rejected",
        search=search,
        property_type=property_type,
    )


@router.get("/admin/properties/{property_id}", name="admin_property_detail")
async def admin_property_detail(
    request: Request,
    property_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Read-only property detail using the approved model relationships."""
    try:
        property_id = str(UUID(property_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Property not found.")

    property_record = load_property_detail(db, property_id)
    if property_record is None:
        raise HTTPException(status_code=404, detail="Property not found.")

    review_success = request.state.session.pop("review_notice", None)
    return render_property_detail(
        request,
        admin,
        property_record,
        review_success=review_success,
    )


@router.post("/admin/properties/{property_id}/review", name="admin_property_review")
async def admin_property_review(
    request: Request,
    property_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Save one administrator decision and its history row atomically."""
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")

    try:
        property_id = str(UUID(property_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Property not found.")

    property_record = load_property_detail(db, property_id)
    if property_record is None:
        raise HTTPException(status_code=404, detail="Property not found.")

    eligible_review_statuses = {
        "Pending",
        "Rejected",
        "More Information Required",
    }
    if property_record.status not in eligible_review_statuses:
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="This property is not awaiting review. No verification decision was saved.",
            status_code=409,
        )

    if not _has_required_submission_files(db, property_id):
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error=(
                "This submission needs at least one property photo and one supporting document "
                "before an administrator can review it."
            ),
            status_code=409,
        )

    decision = form.get("decision", "").strip()
    if decision not in PROPERTY_STATUSES[1:]:
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="Choose Approve, Reject, or Request More Information.",
            status_code=400,
        )

    if property_record.status == decision:
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="This verification decision is already recorded. No duplicate review was saved.",
            status_code=409,
        )

    comment = form.get("review_comment", "").strip()
    if len(comment) > 2000:
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="The review comment must be 2,000 characters or fewer.",
            status_code=400,
        )
    if decision == "More Information Required" and not comment:
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="Add a comment explaining what information is required.",
            status_code=400,
        )

    try:
        previous_status = property_record.status
        result = db.execute(
            update(Property)
            .where(Property.property_id == property_id, Property.status == previous_status)
            .values(status=decision)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.rollback()
            property_record = load_property_detail(db, property_id)
            if property_record is None:
                raise HTTPException(status_code=404, detail="Property not found.")
            return render_property_detail(
                request,
                admin,
                property_record,
                review_error="This property changed while you were reviewing it. No verification decision was saved.",
                status_code=409,
            )

        db.add(
            PropertyReview(
                property_id=property_id,
                administrator_id=admin.user_id,
                decision=decision,
                review_comment=comment or None,
            )
        )
        db.commit()
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        property_record = load_property_detail(db, property_id)
        if property_record is None:
            raise HTTPException(status_code=404, detail="Property not found.")
        return render_property_detail(
            request,
            admin,
            property_record,
            review_error="The review could not be saved. Please try again.",
            status_code=500,
        )

    messages = {
        "Approved": "Property approved. Availability, data-review status and classification were left unchanged.",
        "Rejected": "Property rejected. Availability, data-review status and classification were left unchanged.",
        "More Information Required": "More information requested.",
    }
    request.state.session["review_notice"] = messages[decision]
    submitter = property_record.submitter
    recipient = "".join(ch for ch in (submitter.phone_number or "") if ch.isdigit()) if submitter else ""
    if recipient:
        if decision == "Approved":
            notification = (
                f"RentalVerify update: property {property_record.property_code} has been approved. "
                f"Its availability remains {property_record.availability_status}."
            )
        elif decision == "Rejected":
            notification = f"RentalVerify update: property {property_record.property_code} was rejected."
            if comment:
                notification += f" Reason: {comment}"
        else:
            notification = f"RentalVerify update: property {property_record.property_code} needs more information."
            if comment:
                notification += f" Please provide: {comment}"
            notification += f" Reply RESUBMIT {property_record.property_code} with your additional details."
        try:
            await run_in_threadpool(send_whatsapp_message, f"{recipient}@c.us", notification)
        except Exception:
            # The committed decision remains authoritative if messaging is unavailable.
            request.state.session["review_notice"] = messages[decision] + " WhatsApp notification could not be delivered."
    return RedirectResponse(
        f"/admin/properties/{property_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/admin/logout", name="admin_logout")
async def logout(request: Request):
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")
    request.state.session.clear()
    return RedirectResponse("/admin/login", status_code=status.HTTP_303_SEE_OTHER)

# ---------------------------------------------------------
# LANDLORD AND AGENT ACCOUNT APPLICATIONS
# ---------------------------------------------------------


@router.get("/admin/accounts", name="admin_accounts")
async def admin_accounts(
    request: Request,
    account_status: str = "Pending",
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Display Landlord and Agent account applications with their documents."""

    allowed_statuses = ("Pending", "Approved", "Rejected")

    if account_status not in allowed_statuses:
        account_status = "Pending"

    applications = db.scalars(
        select(User)
        .options(
            selectinload(User.account_reviews_received).selectinload(
                AccountReview.administrator
            ),
            selectinload(User.lifecycle_actions_received).selectinload(
                AccountLifecycleAction.administrator
            ),
        )
        .where(
            User.user_role.in_(("Landlord", "Agent")),
            User.account_status == account_status,
        )
        .order_by(User.created_at.desc())
    ).all()

    # Retrieve all documents belonging to the displayed applicants.
    application_documents = {}

    if applications:
        user_ids = [applicant.user_id for applicant in applications]

        documents = db.scalars(
            select(AccountDocument)
            .where(AccountDocument.user_id.in_(user_ids))
            .order_by(AccountDocument.uploaded_at.desc())
        ).all()

        for document in documents:
            application_documents.setdefault(
                document.user_id, []
            ).append(document)

    pending_count = db.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.user_role.in_(("Landlord", "Agent")),
            User.account_status == "Pending",
        )
    ) or 0

    return templates.TemplateResponse(
        request=request,
        name="account_applications.html",
        context={
            "admin": admin,
            "applications": applications,
            "application_documents": application_documents,
            "selected_status": account_status,
            "statuses": allowed_statuses,
            "pending_count": pending_count,
            "reapplication_permissions": {
                applicant.user_id: reapplication_is_permitted(db, applicant.user_id)
                for applicant in applications
            },
            "csrf_token": csrf_token(request),
            "active_page": "accounts",
            "notice": request.state.session.pop(
                "account_notice", None
            ),
            "error": request.state.session.pop(
                "account_error", None
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/admin/account-documents/{document_id}",
    name="admin_account_document",
)
async def admin_account_document(
    document_id: str,
    download: bool = Query(False),
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Allow administrators to view submitted account documents."""

    document = db.scalar(
        select(AccountDocument).where(
            AccountDocument.document_id == document_id
        )
    )

    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    allowed_dirs = [
        (PROJECT_ROOT / "uploads" / "documents").resolve(),
        (PROJECT_ROOT / "uploads" / "account_documents").resolve(),
    ]

    stored_path = Path(document.file_path)

    if not stored_path.is_absolute():
        file_path = (PROJECT_ROOT / stored_path).resolve()
    else:
        file_path = stored_path.resolve()

    if not any(file_path.is_relative_to(root) for root in allowed_dirs):
        raise HTTPException(status_code=404, detail="Document not found")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="The submitted document file is missing or unavailable.")

    media_types = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
    media_type = media_types.get(file_path.suffix.casefold())
    if media_type is None:
        raise HTTPException(status_code=404, detail="Unsupported document format")
    safe_name = Path(document.original_filename or "identity-document").name.replace("\r", "").replace("\n", "")[:180]

    return FileResponse(
        path=file_path,
        media_type=media_type,
        filename=safe_name,
        content_disposition_type="attachment" if download else "inline",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/admin/supporting-documents/{document_id}", name="admin_supporting_document")
async def admin_supporting_document(
    document_id: str,
    download: bool = Query(False),
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Allow administrators to review a private property supporting document."""
    document = db.scalar(select(SupportingDocument).where(SupportingDocument.document_id == document_id))
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    storage_roots = (
        (PROJECT_ROOT / "uploads" / "documents").resolve(),
        (PROJECT_ROOT / "sample" / "documents").resolve(),
    )
    stored_path = Path(document.document_url)
    file_path = ((PROJECT_ROOT / stored_path).resolve() if not stored_path.is_absolute() else stored_path.resolve())
    if not any(file_path.is_relative_to(storage_root) for storage_root in storage_roots):
        raise HTTPException(status_code=404, detail="Document not found")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="The supporting document file is missing or unavailable.")
    media_types = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
    media_type = media_types.get(file_path.suffix.casefold())
    if media_type is None:
        raise HTTPException(status_code=404, detail="Unsupported document format")
    return FileResponse(path=file_path, media_type=media_type, filename=f"property-supporting-document{file_path.suffix.casefold()}", content_disposition_type="attachment" if download else "inline", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

@router.get(
    "/admin/property-images/{image_id}",
    name="admin_property_image",
)
async def admin_property_image(
    image_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Allow administrators to view uploaded property images."""

    image = db.scalar(
        select(PropertyImage).where(
            PropertyImage.image_id == image_id
        )
    )

    if image is None:
        raise HTTPException(
            status_code=404,
            detail="Property image not found",
        )

    storage_roots = (
        (PROJECT_ROOT / "uploads" / "properties").resolve(),
        (PROJECT_ROOT / "sample" / "property_images").resolve(),
    )

    stored_path = Path(image.image_url)

    if not stored_path.is_absolute():
        file_path = (PROJECT_ROOT / stored_path).resolve()
    else:
        file_path = stored_path.resolve()

    if not any(file_path.is_relative_to(storage_root) for storage_root in storage_roots):
        raise HTTPException(
            status_code=404,
            detail="Property image not found",
        )

    if not file_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Property image not found",
        )

    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }

    media_type = media_types.get(
        file_path.suffix.lower()
    )

    if media_type is None:
        raise HTTPException(
            status_code=404,
            detail="Unsupported image format",
        )

    return FileResponse(
        path=file_path,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
        },
    )

@router.post(
    "/admin/accounts/{user_id}/review",
    name="admin_account_review",
)
async def admin_account_review(
    request: Request,
    user_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Approve or reject a pending Landlord or Agent application."""

    form = await read_form(request)

    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(
            status_code=403,
            detail="Request could not be verified.",
        )

    decision = form.get("decision", "").strip()
    comment = form.get("comments", "").strip()

    if decision not in ("Approved", "Rejected"):
        raise HTTPException(
            status_code=400,
            detail="Choose Approve or Reject.",
        )

    if len(comment) > 2000:
        raise HTTPException(
            status_code=400,
            detail="Comments must not exceed 2,000 characters.",
        )

    applicant = db.scalar(
        select(User).where(
            User.user_id == user_id,
            User.user_role.in_(("Landlord", "Agent")),
        )
    )

    if applicant is None:
        raise HTTPException(
            status_code=404,
            detail="Account application not found.",
        )

    if applicant.account_status != "Pending":
        request.state.session["account_error"] = (
            "This application has already been reviewed."
        )
        return RedirectResponse(
            "/admin/accounts",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        applicant.account_status = decision

        db.add(
            AccountReview(
                user_id=applicant.user_id,
                admin_user_id=admin.user_id,
                event_type=decision,
                comments=comment or None,
            )
        )

        db.commit()

    except SQLAlchemyError:
        db.rollback()
        request.state.session["account_error"] = (
            "The account decision could not be saved. Please try again."
        )
        return RedirectResponse(
            "/admin/accounts",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # Notify the applicant after the database decision is committed.
    phone = "".join(
        character
        for character in (applicant.phone_number or "")
        if character.isdigit()
    )

    if phone:
        chat_id = f"{phone}@c.us"

        if decision == "Approved":
            message = (
                f"Hello {applicant.full_name}, your RentalVerify "
                f"{applicant.user_role} account has been approved. "
                "You can now submit property listings through WhatsApp. "
                "Thank you for registering."
            )
        else:
            message = (
                f"Hello {applicant.full_name}, your RentalVerify "
                f"{applicant.user_role} registration was not approved."
            )
            if comment:
                message += f"\nReason: {comment}"
            message += (
                "\nPlease contact the administration team if you "
                "need further clarification."
            )

        try:
            await run_in_threadpool(
                send_whatsapp_message,
                chat_id,
                message,
            )
        except Exception:
            # The account decision remains saved even if WhatsApp fails.
            request.state.session["account_notice"] = (
                f"Application {decision.lower()}, but the WhatsApp "
                "notification could not be sent."
            )
        else:
            request.state.session["account_notice"] = (
                f"Application {decision.lower()} and applicant notified."
            )
    else:
        request.state.session["account_notice"] = (
            f"Application {decision.lower()}, but no valid phone number "
            "was available for notification."
        )

    return RedirectResponse(
        "/admin/accounts",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/accounts/{user_id}/permit-reapplication",
    name="admin_permit_account_reapplication",
)
async def admin_permit_account_reapplication(
    request: Request,
    user_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Allow a rejected Landlord or Agent to submit one new reviewable application."""
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")

    reason = form.get("reason", "").strip()
    if not reason or len(reason) > 2000:
        raise HTTPException(
            status_code=400,
            detail="Enter a reapplication reason between 1 and 2,000 characters.",
        )
    try:
        user_id = str(UUID(user_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Account application not found.")

    applicant = db.scalar(
        select(User).where(
            User.user_id == user_id,
            User.user_role.in_(("Landlord", "Agent")),
        )
    )
    if applicant is None:
        raise HTTPException(status_code=404, detail="Account application not found.")
    if applicant.account_status != "Rejected":
        request.state.session["account_error"] = (
            "Only a rejected application can be granted reapplication permission."
        )
        return RedirectResponse(
            "/admin/accounts?account_status=Rejected",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    latest_review = db.scalar(
        select(AccountReview)
        .where(AccountReview.user_id == applicant.user_id)
        .order_by(AccountReview.created_at.desc(), AccountReview.review_id.desc())
        .limit(1)
    )
    if latest_review is None or latest_review.event_type != "Rejected":
        request.state.session["account_error"] = (
            "A recorded rejection is required before reapplication can be permitted."
        )
        return RedirectResponse(
            "/admin/accounts?account_status=Rejected",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if reapplication_is_permitted(db, applicant.user_id):
        request.state.session["account_notice"] = (
            f"Reapplication is already permitted for {applicant.full_name}."
        )
        return RedirectResponse(
            "/admin/accounts?account_status=Rejected",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    db.add(
        AccountLifecycleAction(
            user_id=applicant.user_id,
            administrator_id=admin.user_id,
            action_type="ReapplicationPermitted",
            reason=reason,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        request.state.session["account_error"] = (
            "Reapplication permission could not be saved. No changes were kept."
        )
        return RedirectResponse(
            "/admin/accounts?account_status=Rejected",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    phone = "".join(character for character in (applicant.phone_number or "") if character.isdigit())
    if phone:
        try:
            await run_in_threadpool(
                send_whatsapp_message,
                f"{phone}@c.us",
                "An administrator has permitted a new RentalVerify application on your existing account. "
                "Reply 2 to apply as a Landlord or 3 to apply as an Agent. Your previous decision remains on record.",
            )
        except Exception:
            request.state.session["account_notice"] = (
                f"Reapplication permitted for {applicant.full_name}, but the WhatsApp message could not be sent."
            )
        else:
            request.state.session["account_notice"] = (
                f"Reapplication permitted and {applicant.full_name} was notified."
            )
    else:
        request.state.session["account_notice"] = (
            f"Reapplication permitted for {applicant.full_name}; no valid phone number was available."
        )
    return RedirectResponse(
        "/admin/accounts?account_status=Rejected",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/admin/accounts/{user_id}/reactivate",
    name="admin_reactivate_account",
)
async def admin_reactivate_account(
    request: Request,
    user_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_administrator),
):
    """Reactivate an already-approved inactive account without changing its identity."""
    form = await read_form(request)
    if not valid_csrf(request, form.get("csrf_token", "")):
        raise HTTPException(status_code=403, detail="Request could not be verified.")

    reason = form.get("reason", "").strip()
    if not reason or len(reason) > 2000:
        raise HTTPException(
            status_code=400,
            detail="Enter a reactivation reason between 1 and 2,000 characters.",
        )
    try:
        user_id = str(UUID(user_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Account not found.")

    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    destination = (
        "/admin/administrators"
        if target.user_role == "Administrator"
        else "/admin/accounts?account_status=Approved"
    )
    notice_key = "admin_management_notice" if target.user_role == "Administrator" else "account_notice"
    error_key = "admin_management_error" if target.user_role == "Administrator" else "account_error"
    if target.is_active:
        request.state.session[notice_key] = f"{target.full_name}'s account is already active."
        return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)
    if target.account_status != "Approved":
        request.state.session[error_key] = (
            "Rejected applications cannot be reactivated. Permit a new application instead."
            if target.account_status == "Rejected"
            else "Only an approved account can be reactivated."
        )
        return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)

    target.is_active = True
    db.add(
        AccountLifecycleAction(
            user_id=target.user_id,
            administrator_id=admin.user_id,
            action_type="Reactivated",
            reason=reason,
        )
    )
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        request.state.session[error_key] = "The account could not be reactivated. No changes were kept."
        return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)

    request.state.session[notice_key] = f"{target.full_name}'s approved account was reactivated."
    if target.user_role != "Administrator":
        phone = "".join(character for character in (target.phone_number or "") if character.isdigit())
        if phone:
            try:
                await run_in_threadpool(
                    send_whatsapp_message,
                    f"{phone}@c.us",
                    "Your approved RentalVerify account has been reactivated by an administrator.",
                )
            except Exception:
                request.state.session[notice_key] += " The WhatsApp notification could not be sent."
            else:
                request.state.session[notice_key] += " The applicant was notified."
    return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)

