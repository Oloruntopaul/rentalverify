"""End-to-end tests for the OpenWA webhook and WhatsApp journeys."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import (
    AccountDocument,
    AccountLifecycleAction,
    AccountRegistrationSession,
    AccountReview,
    ConversationSession,
    Property,
    PropertyImage,
    PropertyReview,
    SupportingDocument,
    TenantRequest,
    User,
    WhatsAppIdentity,
)
from app.routes import openwa
from app.routes.openwa import router
from app.services import image_upload
from app.services import document_upload
from app.services import property_verification
from app.services import property_image_viewing
from app.services import openwa_onboarding
from app.services.openwa_onboarding import WELCOME_MENU, WhatsAppOnboardingEngine
from app.services.renter_search import SearchPreferences
from app.services.whatsapp_conversation import WhatsAppConversationEngine


WEBHOOK_SECRET = "test-only-openwa-secret"


class OpenWAIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-openwa-test-")
        self.root = Path(self.temp_dir.name)
        self.database_path = self.root / "openwa.sqlite"
        self.engine = create_engine(
            f"sqlite:///{self.database_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
        )
        self.db: Session = self.session_factory()

        self.app = FastAPI()
        self.app.include_router(router)

        def override_get_db():
            request_db = self.session_factory()
            try:
                yield request_db
            finally:
                request_db.close()

        self.app.dependency_overrides[openwa.get_db] = override_get_db
        self.client = TestClient(self.app)

        self.webhook_secret_patch = patch.object(
            openwa, "WEBHOOK_SECRET", WEBHOOK_SECRET
        )
        self.webhook_secret_patch.start()
        self.sender_patch = patch.object(
            openwa,
            "resolve_sender_phone",
            side_effect=lambda sender: openwa.normalize_phone_number(
                sender.split("@", 1)[0]
            ),
        )
        self.sender_patch.start()
        self.reply = AsyncMock()
        self.reply_patch = patch.object(openwa, "send_reply", self.reply)
        self.reply_patch.start()
        self.dedup_patch = patch.object(openwa, "DATABASE_PATH", self.database_path)
        self.dedup_patch.start()
        self.upload_dir = self.root / "uploads" / "properties"
        self.openwa_upload_patch = patch.object(openwa, "UPLOAD_DIR", self.upload_dir)
        self.openwa_upload_patch.start()
        self.image_upload_patch = patch.object(
            image_upload, "UPLOAD_DIR", self.upload_dir
        )
        self.image_upload_patch.start()
        self.base_url_patch = patch.dict(
            "os.environ", {"BASE_URL": "https://rentalverify.example.test"}
        )
        self.base_url_patch.start()

    def tearDown(self) -> None:
        self.base_url_patch.stop()
        self.image_upload_patch.stop()
        self.openwa_upload_patch.stop()
        self.dedup_patch.stop()
        self.reply_patch.stop()
        self.sender_patch.stop()
        self.webhook_secret_patch.stop()
        self.client.close()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _add_user(
        self,
        role: str,
        phone: str,
        *,
        status: str = "Approved",
        name: str | None = None,
    ) -> User:
        user = User(
            full_name=name or f"Private {role} Name",
            phone_number=phone,
            email=None,
            user_role=role,
            account_status=status,
            password_hash=None,
        )
        self.db.add(user)
        self.db.commit()
        return user

    def _post(
        self,
        phone: str,
        body: str = "",
        *,
        key: str = "message-1",
        message_type: str = "text",
        media: dict | None = None,
        from_me: bool = False,
        is_group: bool = False,
        signature: str | None = None,
    ):
        sender = phone + "@c.us"
        payload = {
            "event": "message.received",
            "idempotencyKey": key,
            "data": {
                "from": sender,
                "chatId": sender,
                "body": body,
                "type": message_type,
                "media": media,
                "fromMe": from_me,
                "isGroup": is_group,
            },
        }
        raw_body = json.dumps(payload, separators=(",", ":")).encode()
        if signature is None:
            digest = hmac.new(
                WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256
            ).hexdigest()
            signature = f"sha256={digest}"
        return self.client.post(
            "/openwa/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-OpenWA-Signature": signature,
            },
        )

    def _last_reply(self) -> str:
        return self.reply.await_args.args[1]

    def _start_unknown(self, phone: str) -> str:
        response = self._post(phone, "Hello", key=f"{phone}-welcome")
        self.assertEqual(response.status_code, 200)
        return self._last_reply()

    def _complete_registration(self, phone: str, option: str) -> str:
        self._start_unknown(phone)
        self._post(phone, option, key=f"{phone}-option")
        self._post(phone, "Taylor Applicant", key=f"{phone}-name")
        return self._post(phone, "skip", key=f"{phone}-email").json()["status"]

    def test_welcome_waits_for_role_and_only_renter_selection_shows_eligible_areas(self) -> None:
        owner = self._add_user("Landlord", "+2348010000093")
        self._create_property(owner, "PROP-WELCOME-APETE", location="Apete")
        unreviewed = self._create_property(owner, "PROP-WELCOME-UNREVIEWED", location="Orita")
        unreviewed.data_review_status = "Needs Data Review"
        demonstration = self._create_property(owner, "PROP-WELCOME-DEMO", location="Ikeja")
        demonstration.record_classification = "Demonstration"
        self._create_property(
            owner, "PROP-WELCOME-UNAVAILABLE", location="Akobo", availability="Unavailable"
        )
        self.db.commit()

        renter_phone = "+2348010000094"
        first_welcome = self._start_unknown(renter_phone)
        self.assertEqual(first_welcome, WELCOME_MENU)
        self.assertNotIn("Apete", first_welcome)
        self._post(renter_phone, "1", key="welcome-renter-choice")
        renter_welcome = self._last_reply()
        self.assertIn("Apete — 1 available property", renter_welcome)
        self.assertNotIn("Orita", renter_welcome)
        self.assertNotIn("Ikeja", renter_welcome)
        self.assertNotIn("Akobo", renter_welcome)
        renter_session = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == renter_phone
            )
        )
        self.assertEqual(renter_session.current_step, "renter_location")
        self.assertEqual(json.loads(renter_session.collected_data)["user_role"], "Tenant")

        for suffix, option, role in (("95", "2", "Landlord"), ("96", "3", "Agent")):
            phone = f"+23480100000{suffix}"
            self._start_unknown(phone)
            self._post(phone, option, key=f"welcome-{role.lower()}-choice")
            self.assertIn(f"{role} application", self._last_reply())
            self.assertNotIn("Apete", self._last_reply())
            session = self.db.scalar(
                select(AccountRegistrationSession).where(
                    AccountRegistrationSession.phone_number == phone
                )
            )
            self.assertEqual(json.loads(session.collected_data)["user_role"], role)

    def test_area_discovery_request_is_a_renter_intent(self) -> None:
        owner = self._add_user("Landlord", "+2348010000092")
        self._create_property(owner, "PROP-AREA-ASK", location="Bodija")
        phone = "+2348010000091"
        self._post(phone, "Which areas have rentals?", key="area-discovery-renter-intent")
        self.assertIn("Bodija — 1 available property", self._last_reply())
        self.assertNotIn("How can I help you today?", self._last_reply())

    def _create_property(
        self,
        owner: User,
        code: str,
        *,
        status: str = "Approved",
        availability: str = "Available",
        location: str = "Bodija",
        rent: int = 700_000,
        property_type: str = "Flat",
        bedrooms: int = 2,
        facilities: str = "Parking, Water",
        rent_period: str = "Yearly",
    ) -> Property:
        property_record = Property(
            property_code=code,
            submitter_id=owner.user_id,
            address="12 Example Street",
            location=location,
            rent_amount=Decimal(rent),
            rent_period=rent_period,
            property_type=property_type,
            bedrooms=bedrooms,
            facilities=facilities,
            description="Private owner details must not be sent.",
            status=status,
            availability_status=availability,
            data_review_status="Ready for Listing",
            record_classification="Genuine",
        )
        self.db.add(property_record)
        self.db.commit()
        return property_record

    def test_new_number_receives_welcome_menu(self) -> None:
        self._start_unknown("+2348010000001")
        self.assertIn("Welcome to RentalVerify!", self._last_reply())
        self.assertIn("1. I'm looking for a property (Renter)", self._last_reply())
        self.assertIn("2. I want to list my property (Landlord)", self._last_reply())
        self.assertIn("3. I'm an Agent", self._last_reply())

    def test_new_number_can_begin_landlord_registration(self) -> None:
        self._start_unknown("+2348010000002")
        self._post("+2348010000002", "2", key="landlord-option")
        self.assertIn("Landlord application", self._last_reply())
        self.assertIn("full name", self._last_reply())

    def test_new_number_can_begin_agent_registration(self) -> None:
        self._start_unknown("+2348010000003")
        self._post("+2348010000003", "3", key="agent-option")
        self.assertIn("Agent application", self._last_reply())
        self.assertIn("full name", self._last_reply())

    def test_registration_creates_pending_account_for_admin_review(self) -> None:
        phone = "+2348010000004"
        self._start_unknown(phone)
        self._post(phone, "2", key="registration-option")
        self._post(phone, "Taylor Applicant", key="registration-name")
        self._post(phone, "taylor@example.test", key="registration-email")

        applicant = self.db.scalar(
            select(User).where(User.phone_number == phone)
        )
        review = self.db.scalar(
            select(AccountReview).where(AccountReview.user_id == applicant.user_id)
        )
        self.assertEqual(applicant.full_name, "Taylor Applicant")
        self.assertEqual(applicant.user_role, "Landlord")
        self.assertEqual(applicant.email, "taylor@example.test")
        self.assertEqual(applicant.account_status, "Pending")
        self.assertIsNone(applicant.password_hash)
        self.assertIsNotNone(applicant.phone_verified_at)
        self.assertFalse(applicant.whatsapp_notifications_consent)
        self.assertEqual(review.event_type, "ApplicationSubmitted")
        self.assertIn("awaiting administrator approval", self._last_reply())
        registration = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertEqual(registration.current_step, "registration_document")
        self.assertIn("upload your identity document", self._last_reply())
        with patch.object(document_upload, "DOCUMENT_ROOT", self.root / "uploads" / "documents"):
            self._post(
                phone,
                "Identity Document",
                key="registration-identity-upload",
                message_type="document",
                media={"mimetype": "image/jpeg", "data": self._base64_jpeg(), "filename": "id.jpg"},
            )
            self.assertIn("Identity Document received", self._last_reply())
            self._post(phone, "Done", key="registration-identity-done")
        account_doc = self.db.scalar(select(AccountDocument).where(AccountDocument.user_id == applicant.user_id))
        self.assertEqual(account_doc.document_type, "Identity Document")
        self.assertTrue((self.root / account_doc.file_path).is_file())

    def test_email_entered_as_name_is_rejected_and_optional_email_remains(self) -> None:
        phone = "+2348010000091"
        self._start_unknown(phone)
        self._post(phone, "2", key="email-name-role")
        self._post(phone, "wrong.name@example.test", key="email-as-name")
        self.assertIn("actual full name", self._last_reply())
        state = self.db.scalar(select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone))
        self.assertEqual(state.current_step, "registration_name")
        self._post(phone, "Alex Landlord", key="actual-full-name")
        self._post(phone, "Skip", key="optional-email-skip")
        applicant = self.db.scalar(select(User).where(User.phone_number == phone))
        self.assertEqual(applicant.full_name, "Alex Landlord")
        self.assertIsNone(applicant.email)

    def test_landlord_and_agent_documents_link_to_their_own_account_and_property(self) -> None:
        with patch.object(document_upload, "DOCUMENT_ROOT", self.root / "uploads" / "documents"):
            for role, suffix in (("Landlord", "92"), ("Agent", "93")):
                phone = "+23480100000" + suffix
                user = self._add_user(role, phone)
                self._post(
                    phone,
                    "Identity Document",
                    key=f"{role.lower()}-identity-link",
                    message_type="document",
                    media={"mimetype": "image/jpeg", "data": self._base64_jpeg()},
                )
                identity = self.db.scalar(select(AccountDocument).where(AccountDocument.user_id == user.user_id))
                self.assertEqual(identity.document_type, "Identity Document")
                self.assertTrue((self.root / identity.file_path).is_file())

                property_record = self._create_property(user, f"PROP-{role.upper()}-DOC", status="Pending")
                self.db.add(ConversationSession(
                    user_id=user.user_id,
                    process_type="Property submission",
                    current_step="documents",
                    collected_data=json.dumps({"property_id": property_record.property_id}),
                ))
                self.db.commit()
                doc_type = "Agent Mandate" if role == "Agent" else "Ownership Proof"
                self._post(
                    phone,
                    doc_type,
                    key=f"{role.lower()}-property-doc",
                    message_type="document",
                    media={"mimetype": "image/jpeg", "data": self._base64_jpeg()},
                )
                supporting = self.db.scalar(select(SupportingDocument).where(SupportingDocument.property_id == property_record.property_id))
                self.assertEqual(supporting.document_type, doc_type)
                self.assertTrue((self.root / supporting.document_url).is_file())
                self.assertEqual(property_record.submitter_id, user.user_id)

    def test_wrong_or_missing_property_document_caption_preserves_upload_stage(self) -> None:
        phone = "+2348010000099"
        landlord = self._add_user("Landlord", phone)
        property_record = self._create_property(landlord, "PROP-DOC-ROUTING", status="Pending")
        self.db.add(ConversationSession(
            user_id=landlord.user_id, process_type="Property submission", current_step="documents",
            collected_data=json.dumps({"property_id": property_record.property_id}),
        )); self.db.commit()
        with patch.object(document_upload, "DOCUMENT_ROOT", self.root / "uploads" / "documents"):
            self._post(phone, "Identity Document", key="wrong-property-id", message_type="image", media={"mimetype":"image/jpeg","data":self._base64_jpeg()})
            self.assertIn("cannot be attached to an active property", self._last_reply())
            self._post(phone, "", key="uncaptioned-property-doc", message_type="document", media={"mimetype":"application/pdf","data":"JVBERi0xLjQ="})
            self.assertIn("Caption the file", self._last_reply())
            self.assertEqual(self.db.scalars(select(SupportingDocument).where(SupportingDocument.property_id == property_record.property_id)).all(), [])
            self.assertEqual(self.db.scalars(select(AccountDocument).where(AccountDocument.user_id == landlord.user_id)).all(), [])
            self._post(phone, "Ownership Proof", key="correct-property-doc", message_type="document", media={"mimetype":"image/jpeg","data":self._base64_jpeg()})
        self.assertEqual(self.db.scalars(select(SupportingDocument).where(SupportingDocument.property_id == property_record.property_id)).count() if False else len(self.db.scalars(select(SupportingDocument).where(SupportingDocument.property_id == property_record.property_id)).all()), 1)

    def test_duplicate_phone_registration_is_prevented(self) -> None:
        phone = "+2348010000005"
        existing = self._add_user("Tenant", phone, name="Existing tenant")
        self._start_unknown(phone)
        self._post(phone, "2", key="duplicate-option")
        self._post(phone, "Another Name", key="duplicate-name")
        self._post(phone, "skip", key="duplicate-email")

        users = self.db.scalars(
            select(User).where(User.phone_number == phone)
        ).all()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0].user_id, existing.user_id)
        self.assertIn("already linked", self._last_reply())

    def test_pending_landlord_cannot_submit_property(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000006", status="Pending")
        response = self._post(landlord.phone_number, "Submit", key="pending-landlord")
        self.assertIn("awaiting approval", self._last_reply())
        with self.assertRaises(ValueError):
            WhatsAppConversationEngine(self.db).start(landlord.user_id)

    def test_pending_agent_cannot_submit_property(self) -> None:
        agent = self._add_user("Agent", "+2348010000007", status="Pending")
        self._post(agent.phone_number, "Submit", key="pending-agent")
        self.assertIn("awaiting approval", self._last_reply())
        with self.assertRaises(ValueError):
            WhatsAppConversationEngine(self.db).start(agent.user_id)

    def test_rejected_applicant_can_reapply_without_duplicate_account(self) -> None:
        landlord = self._add_user(
            "Landlord", "+2348010000019", status="Rejected"
        )
        original_id = landlord.user_id
        administrator = self._add_user("Administrator", "+2348010000098")
        original_submission = AccountReview(
            user_id=original_id,
            event_type="ApplicationSubmitted",
            comments="Original application submitted.",
        )
        rejection = AccountReview(
            user_id=original_id,
            admin_user_id=administrator.user_id,
            event_type="Rejected",
            comments="Please provide current ownership proof.",
        )
        self.db.add_all([original_submission, rejection])
        self.db.flush()
        self.db.add(
            AccountLifecycleAction(
                user_id=original_id,
                administrator_id=administrator.user_id,
                action_type="ReapplicationPermitted",
                reason="The missing proof can be provided in a new submission.",
            )
        )
        self.db.commit()
        self._post(landlord.phone_number, "2", key="rejected-landlord-reapply")
        self.assertIn("restart your Landlord application", self._last_reply())
        self._post(landlord.phone_number, "Taylor Applicant", key="rejected-landlord-name")
        self.assertIn("email address", self._last_reply())
        self._post(landlord.phone_number, "skip", key="rejected-landlord-email")
        self.assertIn("new application", self._last_reply())

        users = self.db.scalars(
            select(User).where(User.phone_number == landlord.phone_number)
        ).all()
        self.db.refresh(landlord)
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0].user_id, original_id)
        self.assertEqual(users[0].account_status, "Pending")
        self.assertEqual(users[0].full_name, "Taylor Applicant")
        reapplication = self.db.scalar(
            select(AccountReview).where(
                AccountReview.user_id == original_id,
                AccountReview.event_type == "ApplicationSubmitted",
                AccountReview.comments.like("Reapplication submitted through WhatsApp.%"),
            )
        )
        self.assertIsNotNone(reapplication)
        self.assertIn("Please provide current ownership proof.", rejection.comments)
        self.assertIn('"full_name": "Private Landlord Name"', reapplication.comments)
        self.assertEqual(reapplication.user_id, original_id)

    def test_rejected_applicant_cannot_reapply_until_administrator_permits_it(self) -> None:
        landlord = self._add_user(
            "Landlord", "+2348010000018", status="Rejected"
        )
        administrator = self._add_user("Administrator", "+2348010000097")
        self.db.add(
            AccountReview(
                user_id=landlord.user_id,
                admin_user_id=administrator.user_id,
                event_type="Rejected",
                comments="The submitted identity document was unreadable.",
            )
        )
        self.db.commit()
        self._post(landlord.phone_number, "2", key="rejected-without-permission")
        self.assertIn("administrator must permit", self._last_reply().casefold())
        self.db.refresh(landlord)
        self.assertEqual(landlord.account_status, "Rejected")
        self.assertEqual(self.db.scalars(select(AccountLifecycleAction)).all(), [])

    def test_openwa_phone_matching_uses_nigerian_normalization_and_identity_conflicts(self) -> None:
        self.assertEqual(openwa.normalize_phone_number("0801 000 0001"), "+2348010000001")
        self.assertIsNone(openwa.normalize_phone_number("+447700900000"))

        owner = self._add_user("Landlord", "+2348010000001")
        other = self._add_user("Agent", "+2348010000002")
        self.db.add(
            WhatsAppIdentity(
                user_id=other.user_id,
                identity_type="phone",
                identity_value="08010000001",
            )
        )
        self.db.commit()

        matched, status = openwa.find_submitter(self.db, "+2348010000001")
        self.assertIsNone(matched)
        self.assertEqual(status, "ambiguous")

    def test_approved_landlord_can_start_property_submission(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000008")
        self._post(landlord.phone_number, "Start", key="approved-landlord-menu")
        self.assertEqual(self._last_reply(), WELCOME_MENU)
        self._post(landlord.phone_number, "2", key="approved-landlord")
        self.assertIn("Welcome to RentalVerify property submission", self._last_reply())

    def test_approved_agent_can_start_property_submission(self) -> None:
        agent = self._add_user("Agent", "+2348010000009")
        self._post(agent.phone_number, "Start", key="approved-agent-menu")
        self.assertEqual(self._last_reply(), WELCOME_MENU)
        self._post(agent.phone_number, "3", key="approved-agent")
        self.assertIn("Welcome to RentalVerify property submission", self._last_reply())

    def test_renter_search_needs_no_registration_and_filters_eligible_properties(self) -> None:
        phone = "+2348010000010"
        owner = self._add_user("Landlord", "+2348010000090", name="Do Not Share Owner")
        match = self._create_property(owner, "PROP-MATCH")
        self.db.add(
            PropertyImage(
                property_id=match.property_id,
                image_url="uploads/properties/photo.jpg",
            )
        )
        self.db.commit()
        self._create_property(owner, "PROP-PENDING", status="Pending")
        self._create_property(owner, "PROP-REJECTED", status="Rejected")
        self._create_property(owner, "PROP-UNAVAILABLE", availability="Unavailable")
        self._create_property(owner, "PROP-OVER-BUDGET", rent=900_000)
        self._create_property(owner, "PROP-WRONG-AREA", location="Akobo")

        self._start_unknown(phone)
        self._post(phone, "1", key="renter-option")
        self._post(phone, "Bodija", key="renter-location")
        self._post(phone, "₦800,000", key="renter-budget")
        self._post(phone, "Flat", key="renter-type")
        self._post(phone, "2", key="renter-bedrooms")
        self._post(phone, "Parking, Water", key="renter-facilities")

        reply = self._last_reply()
        self.assertIn("PROP-MATCH", reply)
        self.assertIn("12 Example Street", reply)
        self.assertIn("Location: Bodija", reply)
        self.assertIn("Rent: ₦700,000.00 per Yearly", reply)
        self.assertIn("Type: Flat", reply)
        self.assertIn("Bedrooms: 2", reply)
        self.assertIn(
            "https://rentalverify.example.test/property-images/",
            reply,
        )
        for hidden_code in (
            "PROP-PENDING",
            "PROP-REJECTED",
            "PROP-UNAVAILABLE",
            "PROP-OVER-BUDGET",
            "PROP-WRONG-AREA",
        ):
            self.assertNotIn(hidden_code, reply)
        self.assertNotIn("Do Not Share Owner", reply)

        renter = self.db.scalar(
            select(User).where(User.phone_number == phone)
        )
        request_record = self.db.scalar(
            select(TenantRequest).where(TenantRequest.tenant_id == renter.user_id)
        )
        self.assertEqual(renter.user_role, "Tenant")
        self.assertEqual(renter.account_status, "Pending")
        self.assertIsNone(renter.password_hash)
        self.assertFalse(renter.whatsapp_notifications_consent)
        self.assertEqual(request_record.location, "Bodija")
        self.assertEqual(request_record.maximum_budget, Decimal("800000.00"))
        self.assertEqual(request_record.property_type, "Flat")
        self.assertEqual(request_record.bedrooms, 2)
        self.assertEqual(request_record.facilities, "Parking, Water")

    def test_renter_gets_clear_no_results_response(self) -> None:
        phone = "+2348010000011"
        self._start_unknown(phone)
        for body, key in (
            ("1", "no-result-option"),
            ("Yaba", "no-result-location"),
            ("500000", "no-result-budget"),
            ("Skip", "no-result-type"),
            ("Skip", "no-result-bedrooms"),
            ("Skip", "no-result-facilities"),
        ):
            self._post(phone, body, key=key)
        self.assertIn("No approved and available properties match", self._last_reply())
        self.assertIn("Reply 1 to broaden the area or change your preferences", self._last_reply())

    def test_natural_language_search_matches_multiple_areas_and_reuses_tenant(self) -> None:
        phone = "+2348010000088"
        owner = self._add_user("Landlord", "+2348010000098", name="Private Listing Owner")
        self._create_property(owner, "PROP-NL-BODIJA", location="Bodija")
        self._create_property(owner, "PROP-NL-AKOBO", location="AKOBO, Ibadan", property_type="Apartment")
        self._create_property(owner, "PROP-NL-MONTHLY", location="Bodija", rent_period="Monthly")
        self._create_property(owner, "PROP-NL-PENDING", status="Pending", location="Bodija")
        tenant = self._add_user("Tenant", phone, status="Pending", name="Private Renter")
        self._start_unknown(phone)
        preferences = SearchPreferences(
            ["Bodija", "Akobo"], Decimal("800000"), "Yearly", "Flat", 2, ["Parking"],
        )
        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            response = self._post(
                phone,
                "I need two bedrooms around Bodija or Akobo, budget NGN 800000 yearly with parking",
                key="natural-language-search",
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json().get("status"), "processed", response.text)
        reply = self._last_reply()
        self.assertIn("PROP-NL-BODIJA", reply)
        self.assertIn("PROP-NL-AKOBO", reply)
        self.assertNotIn("PROP-NL-PENDING", reply)
        self.assertNotIn("PROP-NL-MONTHLY", reply)
        self.assertNotIn("Private Listing Owner", reply)
        self.assertEqual(self.db.scalars(select(User).where(User.phone_number == phone)).all(), [tenant])
        request_record = self.db.scalar(select(TenantRequest).where(TenantRequest.tenant_id == tenant.user_id))
        self.assertIn("Bodija or Akobo", request_record.original_message)
        self.assertEqual(request_record.location, "Bodija, Akobo")
        self.assertEqual(request_record.maximum_budget, Decimal("800000.00"))

    def test_good_morning_receives_a_greeting_without_starting_search(self) -> None:
        phone = "+2348010000086"
        with patch.object(openwa_onboarding, "interpret_search") as interpret:
            self._post(phone, "Good morning.", key="natural-greeting-only")
        self.assertIn("Good morning", self._last_reply())
        self.assertIn("I can help you find a property", self._last_reply())
        self.assertIn("I'm looking for a property (Renter)", self._last_reply())
        self.assertNotIn("available in these areas", self._last_reply())
        interpret.assert_not_called()
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.assertEqual(session.current_step, "menu")
        self.assertEqual(self.db.scalars(select(TenantRequest)).all(), [])

    def test_flexible_budget_keeps_high_rent_matches_and_asks_for_bedrooms(self) -> None:
        phone = "+2348010000085"
        owner = self._add_user("Landlord", "+2348010000095")
        high_rent = self._create_property(
            owner,
            "PROP-FLEXIBLE-BUDGET",
            location="Jericho",
            rent=3_500_000,
            property_type="Apartment",
        )
        self._start_unknown(phone)
        preferences = SearchPreferences(
            locations=["Jericho"],
            maximum_budget=None,
            rent_period=None,
            property_type="Apartment",
            bedrooms=None,
            facilities=[],
            budget_mode="flexible",
        )
        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            self._post(
                phone,
                "Hi, I need an apartment in Jericho and my budget is open.",
                key="natural-flexible-budget-start",
            )
        prompt = self._last_reply()
        self.assertIn("budget is flexible", prompt)
        self.assertIn("different price ranges", prompt)
        self.assertIn("preferred number of bedrooms", prompt)
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.assertEqual(session.current_step, "renter_natural_bedrooms")
        self.assertIsNone(json.loads(session.collected_data)["maximum_budget"])
        self.assertEqual(json.loads(session.collected_data)["budget_mode"], "flexible")

        self._post(phone, "2 bedrooms", key="natural-flexible-budget-bedrooms")
        reply = self._last_reply()
        self.assertIn("PROP-FLEXIBLE-BUDGET", reply)
        self.assertIn("₦3,500,000.00", reply)
        self.assertEqual(self.db.scalars(select(TenantRequest)).all(), [])
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.db.refresh(session)
        search_preferences = json.loads(session.collected_data)["search_preferences"]
        self.assertEqual(search_preferences["budget_mode"], "flexible")
        self.assertIsNone(search_preferences["maximum_budget"])
        self.assertIn(high_rent.property_id, json.loads(session.collected_data)["last_search_property_ids"])

    def test_quality_preference_is_acknowledged_without_becoming_a_facility(self) -> None:
        phone = "+2348010000084"
        self._start_unknown(phone)
        preferences = SearchPreferences(
            locations=["Jericho"],
            maximum_budget=None,
            rent_period=None,
            property_type=None,
            bedrooms=None,
            facilities=[],
            budget_mode="flexible",
            quality_preference="somewhere nice",
        )
        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            self._post(
                phone,
                "Money is not really an issue. I just need somewhere nice around Jericho.",
                key="natural-quality-preference",
            )
        reply = self._last_reply()
        self.assertIn("prefer somewhere nice", reply)
        self.assertIn("preferred number of bedrooms", reply)
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.db.refresh(session)
        state = json.loads(session.collected_data)
        self.assertIsNone(state["facilities"])
        self.assertEqual(state["quality_preference"], "somewhere nice")

    def test_incomplete_natural_request_keeps_location_and_distinguishes_missing_budget(self) -> None:
        phone = "+2348010000083"
        self._start_unknown(phone)
        preferences = SearchPreferences(
            locations=["Ibadan"],
            maximum_budget=None,
            rent_period=None,
            property_type=None,
            bedrooms=None,
            facilities=[],
            budget_mode="unspecified",
        )
        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            self._post(phone, "I need a place in Ibadan.", key="natural-missing-budget")
        self.assertIn("search around Ibadan", self._last_reply())
        self.assertIn("maximum budget", self._last_reply())
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.assertEqual(session.current_step, "renter_natural_budget")
        state = json.loads(session.collected_data)
        self.assertEqual(state["locations"], ["Ibadan"])
        self.assertEqual(state["budget_mode"], "unspecified")

        self._post(phone, "My budget is open", key="natural-missing-budget-open-followup")
        self.assertIn("budget is flexible", self._last_reply())
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.db.refresh(session)
        state = json.loads(session.collected_data)
        self.assertEqual(state["locations"], ["Ibadan"])
        self.assertEqual(state["budget_mode"], "flexible")

    def test_empty_search_does_not_return_unreviewed_matches(self) -> None:
        phone = "+2348010000082"
        owner = self._add_user("Landlord", "+2348010000092")
        hidden = self._create_property(owner, "PROP-UNREVIEWED-EMPTY", location="Jericho")
        hidden.data_review_status = "Needs Data Review"
        self.db.commit()
        self._start_unknown(phone)
        preferences = SearchPreferences(
            locations=["Jericho"],
            maximum_budget=Decimal("9000000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            facilities=[],
            budget_mode="maximum",
        )
        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            self._post(phone, "Find a flat in Jericho", key="natural-empty-results")
        reply = self._last_reply()
        self.assertIn("couldn't find any properties", reply.casefold())
        self.assertNotIn(hidden.property_code, reply)

    def test_public_property_image_is_hidden_when_data_review_is_incomplete(self) -> None:
        owner = self._add_user("Landlord", "+2348010000091")
        prop = self._create_property(owner, "PROP-PUBLIC-IMAGE-REVIEW")
        image = PropertyImage(
            property_id=prop.property_id,
            image_url="uploads/properties/never-served.jpg",
        )
        self.db.add(image)
        prop.data_review_status = "Needs Data Review"
        self.db.commit()

        response = self.client.get(f"/property-images/{image.image_id}")
        self.assertEqual(response.status_code, 404)

    def test_search_results_show_photo_menu_and_option_one_does_not_restart_search(self) -> None:
        phone = "+2348010000088"
        tenant = self._add_user("Tenant", phone)
        owner = self._add_user("Landlord", "+2348010000087")
        prop = self._create_property(
            owner,
            "PROP-9088",
            location="Bodija",
            rent=800_000,
            bedrooms=2,
        )
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone,
            whatsapp_chat_id=phone + "@c.us",
            current_step="menu",
            collected_data="{}",
            updated_at=datetime.now(timezone.utc),
        )
        self.db.add(session)
        self.db.commit()
        preferences = SearchPreferences(
            ["Bodija"], Decimal("800000"), "Yearly", "Flat", 2, ["Parking"]
        )

        with patch.object(openwa_onboarding, "interpret_search", return_value=preferences):
            self._post(
                phone,
                "I need a two bedroom flat in Bodija, yearly, with parking",
                key="search-with-photo-menu",
            )
        reply = self._last_reply()
        self.assertIn("1. View property photos", reply)
        self.assertIn("2. View another property", reply)
        self.assertIn("3. Search with different preferences", reply)
        self.assertIn("4. Return to the main menu", reply)
        self.db.refresh(session)
        state = json.loads(session.collected_data)
        self.assertEqual(state["last_search_property_ids"], [prop.property_id])

        self._post(phone, "1", key="search-results-view-photos")
        self.assertIn("no readable property photos", self._last_reply())
        self.db.refresh(session)
        self.assertEqual(session.current_step, "menu")
        self.assertEqual(
            self.db.query(TenantRequest).filter(TenantRequest.tenant_id == tenant.user_id).count(),
            1,
        )

    def test_gemini_failure_falls_back_to_guided_renter_search(self) -> None:
        phone = "+2348010000089"
        self._start_unknown(phone)
        with patch.object(openwa_onboarding, "interpret_search", return_value=None):
            self._post(
                phone,
                "I need two bedrooms around Bodija with parking and a budget",
                key="natural-search-gemini-fallback",
            )
        self.assertIn("maximum budget", self._last_reply())
        state = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertEqual(state.current_step, "renter_natural_budget")
        self.assertEqual(json.loads(state.collected_data)["locations"], ["Bodija"])

    def test_renter_can_request_images_and_select_one_of_recent_results(self) -> None:
        phone = "+2348010000094"
        self._add_user("Tenant", phone)
        owner = self._add_user("Landlord", "+2348010000095")
        props = [self._create_property(owner, f"PROP-910{i}", status="Approved", availability="Available") for i in range(2)]
        for index, prop in enumerate(props):
            image_path = self.root / "uploads" / "properties" / f"listing-{index}.jpg"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(base64.b64decode(self._base64_jpeg()))
            self.db.add(PropertyImage(property_id=prop.property_id, image_url=f"uploads/properties/listing-{index}.jpg"))
        self.db.add(AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone, whatsapp_chat_id=phone+"@c.us", current_step="menu",
            collected_data=json.dumps({
                "last_search_property_ids": [p.property_id for p in props],
                "result_menu_stage": "results",
            }),
            updated_at=datetime.now(timezone.utc),
        ))
        self.db.commit()
        with patch.object(property_image_viewing, "PROJECT_ROOT", self.root), patch.object(property_image_viewing, "IMAGE_ROOT", self.root / "uploads" / "properties"), patch.object(openwa, "send_whatsapp_image") as send_image:
            self._post(phone, "1", key="renter-photo-menu")
            self.assertIn("Which property would you like to view photos for?", self._last_reply())
            self.assertIn("1. PROP-9100", self._last_reply())
            self.assertIn("2. PROP-9101", self._last_reply())
            send_image.assert_not_called()

            response = self._post(phone, "2", key="renter-photo-select-number")
            self.assertEqual(response.json().get("status"), "processed")
            send_image.assert_called_once()
            self.assertIn("PROP-9101", send_image.call_args.args[3])
            self.assertIn("Sent 1 photo", self._last_reply())

            self._post(phone, "2", key="renter-photo-repeat")
            self.assertEqual(send_image.call_count, 2)
            self.assertIn("Sent 1 photo", self._last_reply())

    def test_webhook_selects_by_property_reference_and_routes_photo_to_openwa(self) -> None:
        phone = "+2348010000096"
        self._add_user("Tenant", phone)
        owner = self._add_user("Landlord", "+2348010000097")
        prop = self._create_property(owner, "PROP-9120")
        image_path = self.root / "uploads" / "properties" / "sent.jpg"
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(base64.b64decode(self._base64_jpeg()))
        image = PropertyImage(property_id=prop.property_id, image_url="uploads/properties/sent.jpg")
        self.db.add(image)
        self.db.add(AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone, whatsapp_chat_id=phone+"@c.us", current_step="menu",
            collected_data=json.dumps({
                "last_search_property_ids": [prop.property_id],
                "result_menu_stage": "results",
            }),
            updated_at=datetime.now(timezone.utc),
        ))
        self.db.commit()
        with patch.object(property_image_viewing, "PROJECT_ROOT", self.root), patch.object(property_image_viewing, "IMAGE_ROOT", self.root / "uploads" / "properties"), patch.object(openwa, "send_whatsapp_image") as send_image:
            response = self._post(phone, "PROP-9120", key="renter-photo-view")
        self.assertEqual(response.json().get("status"), "processed")
        send_image.assert_called_once()
        self.assertEqual(send_image.call_args.args[2], "image/jpeg")
        self.assertIn("PROP-9120", send_image.call_args.args[3])

    def test_openwa_photo_failure_keeps_selection_for_retry(self) -> None:
        phone = "+2348010000098"
        self._add_user("Tenant", phone)
        owner = self._add_user("Landlord", "+2348010000099")
        prop = self._create_property(owner, "PROP-9121")
        image_path = self.root / "uploads" / "properties" / "retry.jpg"
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(base64.b64decode(self._base64_jpeg()))
        self.db.add(PropertyImage(property_id=prop.property_id, image_url="uploads/properties/retry.jpg"))
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone,
            whatsapp_chat_id=phone + "@c.us",
            current_step="menu",
            collected_data=json.dumps({
                "last_search_property_ids": [prop.property_id],
                "result_menu_stage": "results",
            }),
            updated_at=datetime.now(timezone.utc),
        )
        self.db.add(session)
        self.db.commit()

        with patch.object(property_image_viewing, "PROJECT_ROOT", self.root), patch.object(property_image_viewing, "IMAGE_ROOT", self.root / "uploads" / "properties"), patch.object(openwa, "send_whatsapp_image", side_effect=[RuntimeError("OpenWA unavailable"), {"messageId": "sent"}]) as send_image:
            first = self._post(phone, "1", key="renter-photo-failure")
            self.assertEqual(first.json().get("status"), "processed")
            self.assertIn("couldn't send the photos", self._last_reply())
            self.db.refresh(session)
            saved_state = json.loads(session.collected_data)
            self.assertEqual(saved_state.get("selected_property_id"), prop.property_id)
            self.assertEqual(saved_state.get("photo_offset"), 0)

            retry = self._post(phone, "2", key="renter-photo-retry")
            self.assertEqual(retry.json().get("status"), "processed")
            self.assertEqual(send_image.call_count, 2)
            self.assertIn("Sent 1 photo", self._last_reply())

    def test_global_menu_commands_work_at_the_renter_budget_step(self) -> None:
        for index, command in enumerate(("Menu", "Hello", "Hi", "Start"), start=1):
            phone = f"+23480100002{index:02d}"
            self._start_unknown(phone)
            self._post(phone, "1", key=f"nav-{index}-renter")
            self._post(phone, "Bodija", key=f"nav-{index}-location")
            self.assertIn("maximum budget", self._last_reply())

            self._post(phone, command, key=f"nav-{index}-command")
            reply = self._last_reply()
            self.assertEqual(reply, WELCOME_MENU)
            registration = self.db.scalar(
                select(AccountRegistrationSession).where(
                    AccountRegistrationSession.phone_number == phone
                )
            )
            self.assertEqual(registration.current_step, "menu")
            self.assertEqual(json.loads(registration.collected_data), {})

    def test_cancel_returns_to_menu_and_keeps_already_saved_property(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000031")
        property_record = self._create_property(
            landlord,
            "PROP-CANCEL-PRESERVED",
            status="Pending",
            availability="Unavailable",
        )
        conversation = ConversationSession(
            user_id=landlord.user_id,
            process_type="Property submission",
            current_step="images",
            collected_data=json.dumps(
                {
                    "property_id": property_record.property_id,
                    "property_code": property_record.property_code,
                }
            ),
        )
        self.db.add(conversation)
        self.db.commit()

        self._post(landlord.phone_number, "Cancel", key="cancel-saved-property")

        self.assertIn("was already saved", self._last_reply())
        self.assertIn(WELCOME_MENU, self._last_reply())
        self.db.refresh(property_record)
        self.db.refresh(conversation)
        saved_property = self.db.scalar(
            select(Property).where(
                Property.property_code == "PROP-CANCEL-PRESERVED"
            )
        )
        self.assertEqual(property_record.status, "Pending")
        self.assertEqual(conversation.current_step, "cancelled")
        self.assertEqual(saved_property.property_id, property_record.property_id)

    def test_restart_restarts_the_renter_journey_from_location(self) -> None:
        phone = "+2348010000032"
        self._start_unknown(phone)
        self._post(phone, "1", key="restart-renter-option")
        self._post(phone, "Bodija", key="restart-renter-location")
        self._post(phone, "Restart", key="restart-renter-command")

        registration = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertIn("start your property search again", self._last_reply())
        self.assertEqual(registration.current_step, "renter_location")
        self.assertEqual(json.loads(registration.collected_data), {})

    def test_restart_restarts_registration_at_the_name_question(self) -> None:
        phone = "+2348010000033"
        self._start_unknown(phone)
        self._post(phone, "2", key="restart-reg-option")
        self._post(phone, "Applicant Name", key="restart-reg-name")
        self._post(phone, "Restart", key="restart-reg-command")

        registration = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertIn("restart your Landlord application", self._last_reply())
        self.assertEqual(registration.current_step, "registration_name")
        self.assertEqual(json.loads(registration.collected_data), {"user_role": "Landlord"})

    def test_restart_without_an_active_journey_returns_to_welcome_menu(self) -> None:
        phone = "+2348010000034"
        self._post(phone, "Restart", key="restart-no-journey")
        self.assertEqual(self._last_reply(), WELCOME_MENU)
        registration = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertEqual(registration.current_step, "menu")

    def test_restart_property_upload_keeps_saved_listing_and_restarts_questions(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000035")
        property_record = self._create_property(
            landlord,
            "PROP-RESTART-PRESERVED",
            status="Pending",
            availability="Unavailable",
        )
        conversation = ConversationSession(
            user_id=landlord.user_id,
            process_type="Property submission",
            current_step="images",
            collected_data=json.dumps(
                {
                    "property_id": property_record.property_id,
                    "property_code": property_record.property_code,
                }
            ),
        )
        self.db.add(conversation)
        self.db.commit()

        self._post(landlord.phone_number, "Restart", key="restart-property-upload")

        self.assertIn("remains saved for administrator review", self._last_reply())
        self.assertIn("Are you submitting as a Landlord or an Agent?", self._last_reply())
        self.db.expire_all()
        saved_property = self.db.scalar(
            select(Property).where(
                Property.property_code == "PROP-RESTART-PRESERVED"
            )
        )
        saved_session = self.db.get(ConversationSession, conversation.session_id)
        self.assertEqual(saved_property.status, "Pending")
        self.assertEqual(saved_session.current_step, "role")
        self.assertEqual(json.loads(saved_session.collected_data), {})

    def test_restart_during_resubmission_preserves_property_and_saved_details(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000038")
        property_record = self._create_property(
            landlord,
            "PROP-RESUBMIT-RESTART",
            status="More Information Required",
            availability="Unavailable",
        )
        collected_data = {
            "property_id": property_record.property_id,
            "property_code": property_record.property_code,
            "resubmission_response": "The title document is attached.",
            "administrator_request": "Please attach the title document.",
        }
        conversation = ConversationSession(
            user_id=landlord.user_id,
            process_type="Property submission",
            current_step="resubmission_documents",
            collected_data=json.dumps(collected_data),
        )
        self.db.add(conversation)
        self.db.commit()

        self._post(landlord.phone_number, "Restart", key="restart-resubmission")

        self.assertIn("Your resubmission for PROP-RESUBMIT-RESTART is saved", self._last_reply())
        self.db.refresh(conversation)
        self.assertEqual(conversation.current_step, "resubmission_documents")
        self.assertEqual(json.loads(conversation.collected_data), collected_data)

    def test_cancel_registration_returns_to_menu_without_creating_account(self) -> None:
        phone = "+2348010000036"
        self._start_unknown(phone)
        self._post(phone, "3", key="cancel-reg-option")
        self._post(phone, "Applicant Name", key="cancel-reg-name")
        self._post(phone, "Cancel", key="cancel-reg-command")

        self.assertIn(WELCOME_MENU, self._last_reply())
        self.assertIsNone(
            self.db.scalar(select(User).where(User.phone_number == phone))
        )
        registration = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self.assertEqual(registration.current_step, "menu")
        self.assertEqual(json.loads(registration.collected_data), {})

    def test_renter_budget_accepts_common_naira_formats_and_rejects_bad_values(self) -> None:
        values = (
            ("700000", "700000.00"),
            ("700,000", "700000.00"),
            ("₦700,000", "700000.00"),
            ("NGN 700000", "700000.00"),
            ("₦900,000", "900000.00"),
        )
        for index, (value, expected) in enumerate(values, start=1):
            phone = f"+23480100004{index:02d}"
            self._start_unknown(phone)
            self._post(phone, "1", key=f"budget-{index}-renter")
            self._post(phone, "Bodija", key=f"budget-{index}-location")
            self._post(phone, value, key=f"budget-{index}-amount")
            registration = self.db.scalar(
                select(AccountRegistrationSession).where(
                    AccountRegistrationSession.phone_number == phone
                )
            )
            self.assertEqual(registration.current_step, "renter_property_type")
            self.assertEqual(
                json.loads(registration.collected_data)["maximum_budget"],
                expected,
            )
            self.assertIn("What type of property", self._last_reply())

        for invalid in ("0", "-1", "20,000,000,000", "70,00", "not money"):
            self.assertIsNone(WhatsAppOnboardingEngine._parse_budget(invalid))

    def test_image_is_ignored_without_a_valid_photo_upload_session(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000012")
        image_data = self._base64_jpeg()
        self._post(
            landlord.phone_number,
            key="image-no-session",
            message_type="image",
            media={"mimetype": "image/jpeg", "data": image_data},
        )
        self.assertIn("no active property photo upload", self._last_reply().casefold())
        self.assertEqual(self.db.scalars(select(PropertyImage)).all(), [])

    def test_valid_property_photo_upload_is_saved(self) -> None:
        landlord = self._add_user("Landlord", "+2348010000013")
        property_record = self._create_property(
            landlord,
            "PROP-IMAGE",
            status="Pending",
            availability="Unavailable",
        )
        self.db.add(
            ConversationSession(
                user_id=landlord.user_id,
                process_type="Property submission",
                current_step="images",
                collected_data=json.dumps(
                    {
                        "property_id": property_record.property_id,
                        "property_code": property_record.property_code,
                    }
                ),
            )
        )
        self.db.commit()

        self._post(
            landlord.phone_number,
            key="image-valid",
            message_type="image",
            media={"mimetype": "image/jpeg", "data": self._base64_jpeg()},
        )
        images = self.db.scalars(
            select(PropertyImage).where(
                PropertyImage.property_id == property_record.property_id
            )
        ).all()
        self.assertEqual(len(images), 1)
        self.assertIn("Photo 1/10 received successfully", self._last_reply())

        self._post(landlord.phone_number, "Done", key="image-finish")
        self.assertIn("ownership or authorisation document", self._last_reply())
        with patch.object(document_upload, "DOCUMENT_ROOT", self.root / "uploads" / "documents"):
            self._post(
                landlord.phone_number,
                "Ownership Proof",
                key="ownership-document-upload",
                message_type="document",
                media={"mimetype": "image/jpeg", "data": self._base64_jpeg()},
            )
            self.assertIn("linked to the property", self._last_reply())
        with (
            patch.object(property_verification, "PROJECT_ROOT", self.root),
            patch.object(property_verification, "UPLOAD_ROOT", self.root / "uploads"),
        ):
            self._post(landlord.phone_number, "Done", key="documents-finish")
        self.assertIn("submitted with 1 photo", self._last_reply())
        supporting_document = self.db.scalar(select(SupportingDocument).where(SupportingDocument.property_id == property_record.property_id))
        self.assertEqual(supporting_document.document_type, "Ownership Proof")
        self.assertTrue((self.root / supporting_document.document_url).is_file())
        self.db.expire_all()
        saved_property = self.db.get(Property, property_record.property_id)
        conversation = self.db.scalar(
            select(ConversationSession).where(
                ConversationSession.user_id == landlord.user_id,
                ConversationSession.process_type == "Property submission",
            )
        )
        self.assertEqual(saved_property.status, "Pending")
        self.assertIn("Verified facts (RentalVerify records)", saved_property.ai_verification_summary)
        self.assertEqual(conversation.current_step, "completed")

    def test_more_information_request_can_be_resubmitted_by_the_property_owner(self) -> None:
        phone = "+2348010000098"
        landlord = self._add_user("Landlord", phone)
        admin = self._add_user("Administrator", "+2348010000099")
        prop = self._create_property(
            landlord,
            "PROP-9901",
            status="More Information Required",
            availability="Unavailable",
        )
        self.db.add(
            PropertyReview(
                property_id=prop.property_id,
                administrator_id=admin.user_id,
                decision="More Information Required",
                review_comment="Please confirm the property access arrangements.",
            )
        )
        self.db.commit()

        self._post(phone, "RESUBMIT PROP-9901", key="resubmit-start")
        self.assertIn("property access arrangements", self._last_reply())
        self._post(phone, "The caretaker will provide access by appointment.", key="resubmit-details")
        self.assertIn("response is saved", self._last_reply())

        with patch.object(document_upload, "DOCUMENT_ROOT", self.root / "uploads" / "documents"):
            self._post(
                phone,
                "Ownership Proof",
                key="resubmit-document",
                message_type="document",
                media={"mimetype": "image/jpeg", "data": self._base64_jpeg()},
            )
        self.assertIn("linked to the property", self._last_reply())

        def commit_without_external_ocr(db, _property_id):
            db.commit()
            return None

        with patch("app.services.whatsapp_conversation.verify_property", side_effect=commit_without_external_ocr):
            self._post(phone, "Done", key="resubmit-done")

        self.db.expire_all()
        saved = self.db.get(Property, prop.property_id)
        session = self.db.scalar(
            select(ConversationSession).where(
                ConversationSession.user_id == landlord.user_id,
                ConversationSession.process_type == "Property submission",
                ConversationSession.current_step == "completed",
            )
        )
        self.assertIn("caretaker will provide access", saved.description)
        self.assertEqual(saved.status, "Pending")
        self.assertEqual(saved.availability_status, "Unavailable")
        self.assertIsNotNone(session)
        self.assertIn("resubmitted for administrator review", self._last_reply())

    def test_public_image_link_only_serves_approved_available_property(self) -> None:
        owner = self._add_user("Landlord", "+2348010000014")
        property_record = self._create_property(owner, "PROP-PUBLIC-IMAGE")
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        image_path = self.upload_dir / "public.jpg"
        image_path.write_bytes(base64.b64decode(self._base64_jpeg()))
        image = PropertyImage(
            property_id=property_record.property_id,
            image_url=str(image_path),
        )
        self.db.add(image)
        self.db.commit()

        response = self.client.get(f"/property-images/{image.image_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")

        property_record.status = "Pending"
        self.db.commit()
        denied = self.client.get(f"/property-images/{image.image_id}")
        self.assertEqual(denied.status_code, 404)

    def test_invalid_webhook_signature_is_rejected(self) -> None:
        response = self._post(
            "+2348010000015", "Hello", key="invalid-signature", signature="invalid"
        )
        self.assertEqual(response.status_code, 401)
        self.reply.assert_not_awaited()

    def test_duplicate_webhook_message_is_processed_once(self) -> None:
        phone = "+2348010000016"
        self._post(phone, "Hello", key="same-message")
        self.assertEqual(self._last_reply().splitlines()[0], "Welcome to RentalVerify! 👋")
        original_session = self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone
            )
        )
        self._post(phone, "2", key="same-message")
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(original_session.current_step, "menu")

    def test_bot_and_group_messages_are_ignored(self) -> None:
        bot_response = self._post(
            "+2348010000017", "Hello", key="from-bot", from_me=True
        )
        group_response = self._post(
            "+2348010000018", "Hello", key="from-group", is_group=True
        )
        self.assertEqual(bot_response.json()["status"], "ignored")
        self.assertEqual(group_response.json()["status"], "ignored")
        self.reply.assert_not_awaited()

    @staticmethod
    def _base64_jpeg() -> str:
        buffer = io.BytesIO()
        Image.new("RGB", (40, 40), color="blue").save(buffer, format="JPEG")
        return base64.b64encode(buffer.getvalue()).decode("ascii")


if __name__ == "__main__":
    unittest.main()
