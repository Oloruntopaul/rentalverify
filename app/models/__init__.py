
"""SQLAlchemy models matching the approved Chapter Three ERD."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def new_uuid() -> str:
    """Return a UUID in the approved 36-character string form."""
    return str(uuid.uuid4())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    full_name: Mapped[str] = mapped_column(String, nullable=False)
    phone_number: Mapped[str] = mapped_column(
        String, unique=True, nullable=False
    )
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    user_role: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    password_hash: Mapped[str | None] = mapped_column(
        String, nullable=True
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    profile_picture_path: Mapped[str | None] = mapped_column(
        String, nullable=True, default=None, server_default=text("NULL")
    )

    whatsapp_notifications_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    # Keep the most recent grant time even after consent is withdrawn.
    whatsapp_consent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
        server_default=text("NULL"),
    )

    # Account approval workflow.
    account_status: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="Pending",
        server_default=text("'Pending'"),
    )

    # Time when the WhatsApp phone identity was verified.
    phone_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )

    __table_args__ = (
        CheckConstraint(
            "user_role IN ('Tenant', 'Landlord', 'Agent', 'Administrator')",
            name="ck_users_role",
        ),
        CheckConstraint(
            "account_status IN ('Pending', 'Approved', 'Rejected')",
            name="ck_users_account_status",
        ),
    )

    # Existing relationships.
    submitted_properties: Mapped[list[Property]] = relationship(
        back_populates="submitter",
        foreign_keys="Property.submitter_id",
    )

    tenant_requests: Mapped[list[TenantRequest]] = relationship(
        back_populates="tenant"
    )

    conversation_sessions: Mapped[list[ConversationSession]] = relationship(
        back_populates="user"
    )

    property_reviews: Mapped[list[PropertyReview]] = relationship(
        back_populates="administrator",
        foreign_keys="PropertyReview.administrator_id",
    )
    property_data_review_actions: Mapped[list[PropertyDataReviewHistory]] = relationship(
        back_populates="administrator",
        foreign_keys="PropertyDataReviewHistory.administrator_id",
    )

    # New account approval relationships.
    account_reviews_received: Mapped[list[AccountReview]] = relationship(
        back_populates="user",
        foreign_keys="AccountReview.user_id",
    )

    account_reviews_administered: Mapped[list[AccountReview]] = relationship(
        back_populates="administrator",
        foreign_keys="AccountReview.admin_user_id",
    )
    lifecycle_actions_received: Mapped[list[AccountLifecycleAction]] = relationship(
        back_populates="user",
        foreign_keys="AccountLifecycleAction.user_id",
    )
    lifecycle_actions_administered: Mapped[list[AccountLifecycleAction]] = relationship(
        back_populates="administrator",
        foreign_keys="AccountLifecycleAction.administrator_id",
    )

    whatsapp_identities: Mapped[list[WhatsAppIdentity]] = relationship(
        back_populates="user",
        passive_deletes=True,
    )
    renter_interests: Mapped[list[PropertyInterest]] = relationship(
        back_populates="renter",
        foreign_keys="PropertyInterest.renter_user_id",
    )
    managed_interests: Mapped[list[PropertyInterest]] = relationship(
        back_populates="contact_user",
        foreign_keys="PropertyInterest.contact_user_id",
    )


class Property(Base):
    __tablename__ = "properties"

    property_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_code: Mapped[str] = mapped_column(
        String, unique=True, nullable=False
    )
    submitter_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    address: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str] = mapped_column(String, nullable=False)
    rent_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False
    )
    rent_period: Mapped[str] = mapped_column(String, nullable=False)
    property_type: Mapped[str] = mapped_column(String, nullable=False)
    bedrooms: Mapped[int] = mapped_column(Integer, nullable=False)
    facilities: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="Pending"
    )
    availability_status: Mapped[str] = mapped_column(
        String, nullable=False, default="Unavailable"
    )
    data_review_status: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="Needs Data Review",
        server_default=text("'Needs Data Review'"),
    )
    record_classification: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="Unconfirmed",
        server_default=text("'Unconfirmed'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        nullable=False,
    )
    ai_verification_summary: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('Pending', 'Approved', 'Rejected', "
            "'More Information Required')",
            name="ck_properties_status",
        ),
        CheckConstraint(
            "availability_status IN ('Available', 'Unavailable')",
            name="ck_properties_availability",
        ),
        CheckConstraint(
            "data_review_status IN ('Needs Data Review', 'Ready for Listing')",
            name="ck_properties_data_review_status",
        ),
        CheckConstraint(
            "record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration')",
            name="ck_properties_record_classification",
        ),
    )

    submitter: Mapped[User] = relationship(
        back_populates="submitted_properties",
        foreign_keys=[submitter_id],
    )
    images: Mapped[list[PropertyImage]] = relationship(
        back_populates="property"
    )
    supporting_documents: Mapped[list[SupportingDocument]] = relationship(
        back_populates="property"
    )
    reviews: Mapped[list[PropertyReview]] = relationship(
        back_populates="property"
    )
    verification_checks: Mapped[list[PropertyVerificationCheck]] = relationship(
        back_populates="property"
    )
    data_review_history: Mapped[list[PropertyDataReviewHistory]] = relationship(
        back_populates="property",
        order_by="PropertyDataReviewHistory.changed_at.desc()",
        passive_deletes="all",
    )
    interests: Mapped[list[PropertyInterest]] = relationship(
        back_populates="property"
    )


class PropertyInterest(Base):
    """A renter's interest and optional request to be introduced to a listing contact."""

    __tablename__ = "property_interests"

    interest_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id"), nullable=False
    )
    renter_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id"), nullable=True
    )
    renter_whatsapp_number: Mapped[str] = mapped_column(
        String, nullable=False
    )
    contact_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="Interested", server_default=text("'Interested'")
    )
    contact_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    notification_status: Mapped[str] = mapped_column(
        String, nullable=False, default="Not requested", server_default=text("'Not requested'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "property_id",
            "renter_whatsapp_number",
            name="uq_property_interest_renter",
        ),
        CheckConstraint(
            "status IN ('Interested', 'Pending', 'Contacted', 'Closed')",
            name="ck_property_interest_status",
        ),
        CheckConstraint(
            "notification_status IN ('Not requested', 'Pending', 'Sent', 'Failed', 'Unavailable')",
            name="ck_property_interest_notification_status",
        ),
    )

    property: Mapped[Property] = relationship(back_populates="interests")
    renter: Mapped[User | None] = relationship(
        back_populates="renter_interests",
        foreign_keys=[renter_user_id],
    )
    contact_user: Mapped[User | None] = relationship(
        back_populates="managed_interests",
        foreign_keys=[contact_user_id],
    )


class PropertyImage(Base):
    __tablename__ = "property_images"

    image_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id"), nullable=False
    )
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    perceptual_hash: Mapped[str | None] = mapped_column(
        String, nullable=True
    )

    property: Mapped[Property] = relationship(
        back_populates="images"
    )


class SupportingDocument(Base):
    __tablename__ = "supporting_documents"

    document_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id"), nullable=False
    )
    document_type: Mapped[str] = mapped_column(String, nullable=False)
    document_url: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    property: Mapped[Property] = relationship(
        back_populates="supporting_documents"
    )


class PropertyReview(Base):
    __tablename__ = "property_reviews"

    review_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id"), nullable=False
    )
    administrator_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String, nullable=False)
    review_comment: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    reviewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "decision IN ('Approved', 'Rejected', "
            "'More Information Required')",
            name="ck_property_reviews_decision",
        ),
    )

    property: Mapped[Property] = relationship(
        back_populates="reviews"
    )
    administrator: Mapped[User] = relationship(
        back_populates="property_reviews",
        foreign_keys=[administrator_id],
    )


class PropertyDataReviewHistory(Base):
    """Append-only record of administrator changes to listing readiness."""

    __tablename__ = "property_data_review_history"

    history_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    previous_data_review_status: Mapped[str] = mapped_column(String, nullable=False)
    new_data_review_status: Mapped[str] = mapped_column(String, nullable=False)
    previous_record_classification: Mapped[str] = mapped_column(String, nullable=False)
    new_record_classification: Mapped[str] = mapped_column(String, nullable=False)
    administrator_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "previous_data_review_status IN ('Needs Data Review', 'Ready for Listing')",
            name="ck_property_data_review_history_previous_status",
        ),
        CheckConstraint(
            "new_data_review_status IN ('Needs Data Review', 'Ready for Listing')",
            name="ck_property_data_review_history_new_status",
        ),
        CheckConstraint(
            "previous_record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration')",
            name="ck_property_data_review_history_previous_classification",
        ),
        CheckConstraint(
            "new_record_classification IN ('Unconfirmed', 'Genuine', 'Demonstration')",
            name="ck_property_data_review_history_new_classification",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_property_data_review_history_reason",
        ),
    )

    property: Mapped[Property] = relationship(back_populates="data_review_history")
    administrator: Mapped[User] = relationship(
        back_populates="property_data_review_actions",
        foreign_keys=[administrator_id],
    )


class PropertyVerificationCheck(Base):
    __tablename__ = "property_verification_checks"

    check_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    property_id: Mapped[str] = mapped_column(
        ForeignKey("properties.property_id"), nullable=False
    )
    check_type: Mapped[str] = mapped_column(String, nullable=False)
    check_result: Mapped[str] = mapped_column(String, nullable=False)
    check_details: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "check_type IN ('Duplicate Image', 'Document OCR')",
            name="ck_verification_check_type",
        ),
        CheckConstraint(
            "check_result IN ('Possible Duplicate', 'No Duplicate', "
            "'Text Extracted', 'No Readable Text', 'Unavailable')",
            name="ck_verification_check_result",
        ),
    )

    property: Mapped[Property] = relationship(
        back_populates="verification_checks"
    )


class TenantRequest(Base):
    __tablename__ = "tenant_requests"

    request_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    original_message: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str] = mapped_column(String, nullable=False)
    maximum_budget: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False
    )
    property_type: Mapped[str | None] = mapped_column(
        String, nullable=True
    )
    bedrooms: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    facilities: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    tenant: Mapped[User] = relationship(
        back_populates="tenant_requests"
    )


class ConversationSession(Base):
    __tablename__ = "conversation_sessions"

    session_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    process_type: Mapped[str] = mapped_column(String, nullable=False)
    current_step: Mapped[str] = mapped_column(String, nullable=False)
    collected_data: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint(
            "process_type IN ('Property submission', 'Tenant request')",
            name="ck_conversation_process_type",
        ),
    )

    user: Mapped[User] = relationship(
        back_populates="conversation_sessions"
    )


class AccountReview(Base):
    __tablename__ = "account_reviews"

    review_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    admin_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id"), nullable=True
    )
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    comments: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('ApplicationSubmitted', 'Approved', 'Rejected')",
            name="ck_account_reviews_event_type",
        ),
    )

    user: Mapped[User] = relationship(
        back_populates="account_reviews_received",
        foreign_keys=[user_id],
    )
    administrator: Mapped[User | None] = relationship(
        back_populates="account_reviews_administered",
        foreign_keys=[admin_user_id],
    )


class AccountLifecycleAction(Base):
    """Append-only administrator actions that do not decide account approval."""

    __tablename__ = "account_lifecycle_actions"

    action_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    administrator_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    action_type: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "action_type IN ('ReapplicationPermitted', 'Reactivated')",
            name="ck_account_lifecycle_action_type",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_account_lifecycle_action_reason",
        ),
    )

    user: Mapped[User] = relationship(
        back_populates="lifecycle_actions_received",
        foreign_keys=[user_id],
    )
    administrator: Mapped[User] = relationship(
        back_populates="lifecycle_actions_administered",
        foreign_keys=[administrator_id],
    )


class WhatsAppIdentity(Base):
    __tablename__ = "whatsapp_identities"

    identity_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    identity_type: Mapped[str] = mapped_column(
        String, nullable=False
    )
    identity_value: Mapped[str] = mapped_column(
        String, nullable=False
    )
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint(
            "identity_type IN ('lid', 'phone')",
            name="ck_whatsapp_identity_type",
        ),
        UniqueConstraint(
            "identity_type",
            "identity_value",
            name="uq_whatsapp_identity_value",
        ),
        UniqueConstraint(
            "user_id",
            "identity_type",
            name="uq_whatsapp_user_identity_type",
        ),
    )

    user: Mapped[User] = relationship(
        back_populates="whatsapp_identities"
    )
class AccountRegistrationSession(Base):
    __tablename__ = "account_registration_sessions"

    session_id: Mapped[str] = mapped_column(
        String(36), primary_key=True
    )
    phone_number: Mapped[str] = mapped_column(
        String, unique=True, nullable=False
    )
    whatsapp_chat_id: Mapped[str | None] = mapped_column(
        String, nullable=True
    )
    current_step: Mapped[str] = mapped_column(
        String, nullable=False
    )
    collected_data: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AccountDocument(Base):
    __tablename__ = "account_documents"

    document_id: Mapped[str] = mapped_column(
        String(36), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"), nullable=False
    )
    document_type: Mapped[str] = mapped_column(
        String, nullable=False
    )
    file_path: Mapped[str] = mapped_column(
        Text, nullable=False
    )
    original_filename: Mapped[str | None] = mapped_column(
        String, nullable=True
    )
    mime_type: Mapped[str] = mapped_column(
        String, nullable=False
    )
    review_status: Mapped[str] = mapped_column(
        String, nullable=False, default="Pending"
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "document_type IN ('Identity Document', "
            "'Ownership Proof', 'Agent Mandate', 'Other')",
            name="ck_account_documents_type",
        ),
        CheckConstraint(
            "review_status IN ('Pending', 'Accepted', 'Rejected')",
            name="ck_account_documents_review_status",
        ),
    )

__all__ = [
    "AccountDocument",
    "AccountRegistrationSession",
    "AccountReview",
    "ConversationSession",
    "Property",
    "PropertyDataReviewHistory",
    "PropertyImage",
    "PropertyInterest",
    "PropertyReview",
    "PropertyVerificationCheck",
    "SupportingDocument",
    "TenantRequest",
    "User",
    "WhatsAppIdentity",
]
