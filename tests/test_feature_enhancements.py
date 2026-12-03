"""Focused coverage for administrator, availability, area, and interest features."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import database
from app.database import Base
from app.models import (
    AccountLifecycleAction,
    AccountRegistrationSession,
    AccountReview,
    Property,
    PropertyDataReviewHistory,
    PropertyImage,
    PropertyInterest,
    PropertyReview,
    SupportingDocument,
    User,
)
from app.routes import admin_features, auth as auth_routes
from app.services import property_interest
from app.services.openwa_onboarding import WhatsAppOnboardingEngine
from app.services.renter_search import available_property_areas
from app.session import SignedSessionMiddleware


def make_request(path: str, form: dict[str, str], session: dict | None = None) -> Request:
    body = urlencode(form).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request_app = FastAPI()
    request_app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).resolve().parents[1] / "app" / "static"),
        name="static",
    )
    request = Request(
        {
            "app": request_app,
            "router": request_app.router,
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "server": ("testserver", 80),
            "client": ("testclient", 1234),
        },
        receive,
    )
    request.state.session = session if session is not None else {"csrf_token": "test-token"}
    return request


class FeatureEnhancementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-feature-test-")
        self.root = Path(self.temp_dir.name)
        self.engine = create_engine(
            f"sqlite:///{(self.root / 'feature-test.sqlite').as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.admin = self._user("Administrator", "+2348012345001", "admin@example.test")
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _user(
        self,
        role: str,
        phone: str | None = None,
        email: str | None = None,
        *,
        name: str | None = None,
        consent: bool = False,
        phone_verified: bool = False,
        active: bool = True,
        password_hash: str | None = None,
    ) -> User:
        phone = phone or f"+2348{uuid.uuid4().int % 10**9:09d}"
        user = User(
            full_name=name or f"Test {role}",
            phone_number=phone,
            email=email,
            user_role=role,
            account_status="Approved",
            is_active=active,
            password_hash=password_hash,
            whatsapp_notifications_consent=consent,
            phone_verified_at=datetime.now(timezone.utc) if phone_verified else None,
        )
        self.db.add(user)
        self.db.flush()
        return user

    def _property(
        self,
        submitter: User,
        code: str,
        *,
        location: str = "Bodija",
        status: str = "Approved",
        availability: str = "Available",
    ) -> Property:
        record = Property(
            property_code=code,
            submitter_id=submitter.user_id,
            address=f"{code} address",
            location=location,
            rent_amount=Decimal("900000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            facilities="Parking, Water",
            description="A two-bedroom flat near amenities.",
            status=status,
            availability_status=availability,
            data_review_status="Ready for Listing",
            record_classification="Genuine",
        )
        self.db.add(record)
        self.db.flush()
        return record

    def _admin_client(self, *, authenticated: bool, user_id: str | None = None) -> TestClient:
        app = FastAPI()
        app.add_middleware(
            SignedSessionMiddleware,
            secret_key="test-only-session-secret",
            cookie_name="feature-test-session",
            max_age=3600,
        )
        app.mount(
            "/static",
            StaticFiles(directory=Path(__file__).resolve().parents[1] / "app" / "static"),
            name="static",
        )
        app.include_router(auth_routes.router)
        app.include_router(admin_features.router)

        def override_db():
            yield self.db

        app.dependency_overrides[auth_routes.get_db] = override_db
        app.dependency_overrides[admin_features.get_db] = override_db
        client = TestClient(app, follow_redirects=False)
        if authenticated:
            signer = SignedSessionMiddleware(
                app,
                secret_key="test-only-session-secret",
                cookie_name="feature-test-session",
                max_age=3600,
            )
            client.cookies.set(
                "feature-test-session",
                signer._encode(
                    {"admin_user_id": user_id or self.admin.user_id, "csrf_token": "test-token"}
                ),
            )
        return client

    def test_admin_creation_hashes_password_and_rejects_duplicate_email(self) -> None:
        form = {
            "csrf_token": "test-token",
            "full_name": "Supervisor Example",
            "email": "Supervisor@Example.test",
            "password": "long-secure-password-123",
        }
        response = asyncio.run(
            admin_features.create_administrator(
                make_request("/admin/administrators", form), self.db, self.admin
            )
        )
        self.assertEqual(response.status_code, 303)
        created = self.db.scalar(
            select(User).where(User.user_role == "Administrator", User.email == "supervisor@example.test")
        )
        self.assertIsNotNone(created)
        self.assertTrue(created.is_active)
        self.assertTrue(auth_routes.verify_scrypt_password(form["password"], created.password_hash))
        self.assertNotEqual(created.password_hash, form["password"])

        duplicate_form = {**form, "email": " SUPERVISOR@example.test "}
        duplicate = asyncio.run(
            admin_features.create_administrator(
                make_request("/admin/administrators", duplicate_form), self.db, self.admin
            )
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(
            self.db.scalar(
                select(func.count()).select_from(User).where(User.user_role == "Administrator")
            ),
            2,
        )

    def test_admin_cannot_deactivate_self_and_inactive_admin_cannot_log_in(self) -> None:
        self_deactivate = asyncio.run(
            admin_features.deactivate_administrator(
                self.admin.user_id,
                make_request(
                    f"/admin/administrators/{self.admin.user_id}/deactivate",
                    {"csrf_token": "test-token"},
                ),
                self.db,
                self.admin,
            )
        )
        self.assertEqual(self_deactivate.status_code, 303)
        self.assertTrue(self.admin.is_active)

        target = self._user(
            "Administrator",
            "+2348012345002",
            "inactive@example.test",
            active=True,
            password_hash=admin_features._hash_password("another-secure-password"),
        )
        self.db.commit()
        deactivated = asyncio.run(
            admin_features.deactivate_administrator(
                target.user_id,
                make_request(
                    f"/admin/administrators/{target.user_id}/deactivate",
                    {"csrf_token": "test-token"},
                ),
                self.db,
                self.admin,
            )
        )
        self.assertEqual(deactivated.status_code, 303)
        self.db.refresh(target)
        self.assertFalse(target.is_active)
        request = make_request(
            "/admin/login",
            {
                "csrf_token": "test-token",
                "email": target.email,
                "password": "another-secure-password",
            },
        )
        login = asyncio.run(auth_routes.login_submit(request, self.db))
        self.assertEqual(login.status_code, 401)
        self.assertFalse(target.is_active)

    def test_reapplication_permission_is_admin_only_audited_and_does_not_approve(self) -> None:
        applicant = self._user("Landlord", "+2348012345031")
        applicant.account_status = "Rejected"
        rejection = AccountReview(
            user_id=applicant.user_id,
            admin_user_id=self.admin.user_id,
            event_type="Rejected",
            comments="Please submit current ownership proof.",
        )
        self.db.add(rejection)
        self.db.commit()
        payload = {
            "csrf_token": "test-token",
            "reason": "The missing proof can be provided in a new submission.",
        }

        with patch.object(auth_routes, "send_whatsapp_message") as notify:
            with self._admin_client(authenticated=False) as anonymous:
                unauthenticated = anonymous.post(
                    f"/admin/accounts/{applicant.user_id}/permit-reapplication",
                    data=payload,
                )
            with self._admin_client(authenticated=True) as client:
                invalid_csrf = client.post(
                    f"/admin/accounts/{applicant.user_id}/permit-reapplication",
                    data={**payload, "csrf_token": "invalid"},
                )
                page_before = client.get("/admin/accounts?account_status=Rejected")
                permitted = client.post(
                    f"/admin/accounts/{applicant.user_id}/permit-reapplication",
                    data=payload,
                )
                page_after = client.get("/admin/accounts?account_status=Rejected")

        self.assertEqual(unauthenticated.status_code, 303)
        self.assertEqual(invalid_csrf.status_code, 403)
        self.assertEqual(page_before.status_code, 200)
        self.assertIn("Please submit current ownership proof.", page_before.text)
        self.assertIn("Permit Reapplication", page_before.text)
        self.assertEqual(permitted.status_code, 303)
        self.assertEqual(page_after.status_code, 200)
        self.assertIn("Reapplication is permitted", page_after.text)
        notify.assert_called_once()
        self.db.refresh(applicant)
        self.assertEqual(applicant.account_status, "Rejected")
        self.assertTrue(applicant.is_active)
        actions = self.db.scalars(
            select(AccountLifecycleAction).where(
                AccountLifecycleAction.user_id == applicant.user_id
            )
        ).all()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, "ReapplicationPermitted")
        self.assertEqual(actions[0].administrator_id, self.admin.user_id)
        self.assertEqual(
            actions[0].reason,
            "The missing proof can be provided in a new submission.",
        )
        history = self.db.scalars(
            select(AccountReview)
            .where(AccountReview.user_id == applicant.user_id)
            .order_by(AccountReview.created_at.asc())
        ).all()
        self.assertEqual([item.event_type for item in history], ["Rejected"])
        self.assertEqual(history[0].comments, "Please submit current ownership proof.")

    def test_account_reactivation_requires_approved_inactive_account_and_is_audited(self) -> None:
        approved = self._user("Landlord", "+2348012345032", active=False)
        rejected = self._user("Agent", "+2348012345033", active=False)
        rejected.account_status = "Rejected"
        admin_target = self._user(
            "Administrator",
            "+2348012345034",
            "disabled-admin@example.test",
            active=False,
            password_hash=admin_features._hash_password("disabled-admin-password"),
        )
        self.db.commit()
        approved_id = approved.user_id
        rejected_id = rejected.user_id
        admin_target_id = admin_target.user_id
        payload = {
            "csrf_token": "test-token",
            "reason": "The suspension has been reviewed and may be lifted.",
        }

        with patch.object(auth_routes, "send_whatsapp_message") as notify:
            with self._admin_client(authenticated=False) as client:
                unauthorized = client.post(
                    f"/admin/accounts/{approved_id}/reactivate",
                    data=payload,
                )
            with self._admin_client(authenticated=True) as client:
                approved_page = client.get("/admin/accounts?account_status=Approved")
                reactivated = client.post(
                    f"/admin/accounts/{approved_id}/reactivate",
                    data=payload,
                )
                rejected_response = client.post(
                    f"/admin/accounts/{rejected_id}/reactivate",
                    data=payload,
                )
                admin_page = client.get("/admin/administrators")
                admin_reactivated = client.post(
                    f"/admin/accounts/{admin_target_id}/reactivate",
                    data=payload,
                )

        self.assertEqual(unauthorized.status_code, 303)
        self.assertEqual(approved_page.status_code, 200)
        self.assertIn("Reactivate Approved Account", approved_page.text)
        self.assertEqual(reactivated.status_code, 303)
        self.assertEqual(rejected_response.status_code, 303)
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn(f"/admin/accounts/{admin_target_id}/reactivate", admin_page.text)
        self.assertEqual(admin_reactivated.status_code, 303)
        self.assertEqual(notify.call_count, 1)
        self.db.refresh(approved)
        self.db.refresh(rejected)
        self.db.refresh(admin_target)
        self.assertEqual(approved.user_id, approved_id)
        self.assertTrue(approved.is_active)
        self.assertEqual(approved.account_status, "Approved")
        self.assertFalse(rejected.is_active)
        self.assertEqual(rejected.account_status, "Rejected")
        self.assertTrue(admin_target.is_active)
        self.assertEqual(admin_target.user_id, admin_target_id)
        actions = self.db.scalars(
            select(AccountLifecycleAction).where(
                AccountLifecycleAction.action_type == "Reactivated"
            )
        ).all()
        self.assertEqual({item.user_id for item in actions}, {approved_id, admin_target_id})
        self.assertTrue(all(item.administrator_id == self.admin.user_id for item in actions))
        self.assertTrue(all(item.reason == payload["reason"] for item in actions))

    def test_admin_management_is_not_available_without_an_admin_session(self) -> None:
        landlord = self._user("Landlord", "+2348012345070")
        property_record = self._property(landlord, "PROP-UNAUTHORIZED")
        self.db.commit()
        with self._admin_client(authenticated=False) as client:
            response = client.get("/admin/administrators")
            create_response = client.post(
                "/admin/administrators",
                data={"full_name": "Intruder", "email": "intruder@example.test", "password": "not-a-valid-password"},
            )
            availability_response = client.post(
                f"/admin/properties/{property_record.property_id}/availability",
                data={"csrf_token": "anything", "availability_status": "Unavailable"},
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin/login")
        self.assertEqual(create_response.status_code, 303)
        self.assertEqual(availability_response.status_code, 303)
        self.db.refresh(property_record)
        self.assertEqual(property_record.availability_status, "Available")

    def test_admin_pages_render_and_availability_form_updates_the_listing(self) -> None:
        landlord = self._user("Landlord", "+2348012345060")
        property_record = self._property(landlord, "PROP-ADMIN-PAGE")
        blocked_property = self._property(
            landlord,
            "PROP-ADMIN-BLOCKED",
            location="Akobo",
            status="Rejected",
            availability="Unavailable",
        )
        blocked_property.data_review_status = "Needs Data Review"
        blocked_property.record_classification = "Unconfirmed"
        renter = self._user("Tenant", "+2348012345061")
        self.db.add(
            PropertyInterest(
                property_id=property_record.property_id,
                renter_user_id=renter.user_id,
                renter_whatsapp_number=renter.phone_number,
                contact_user_id=landlord.user_id,
                status="Pending",
                contact_requested=True,
                notification_status="Failed",
            )
        )
        self.db.commit()
        with self._admin_client(authenticated=True) as client:
            admin_page = client.get("/admin/administrators")
            interest_page = client.get("/admin/interests")
            update = client.post(
                f"/admin/properties/{property_record.property_id}/availability",
                data={"csrf_token": "test-token", "availability_status": "Unavailable"},
            )
            properties_page = client.get("/admin/properties")

        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("Administrator accounts", admin_page.text)
        self.assertEqual(interest_page.status_code, 200)
        self.assertIn("Renter Interests", interest_page.text)
        self.assertIn("PROP-ADMIN-PAGE", interest_page.text)
        self.assertIn("Failed", interest_page.text)
        self.assertEqual(update.status_code, 303)
        self.assertEqual(properties_page.status_code, 200)
        self.assertIn("PROP-ADMIN-PAGE is now Unavailable", properties_page.text)
        for indicator in ("Verification", "Availability", "Data Review", "Classification", "Renter Visibility"):
            self.assertIn(indicator, properties_page.text)
        self.assertIn("Not Listed", properties_page.text)
        self.assertIn("Rejected", properties_page.text)
        self.assertIn("Unavailable", properties_page.text)
        self.assertIn("Data Review Required", properties_page.text)
        self.assertIn("Classification Required", properties_page.text)
        self.db.refresh(property_record)
        self.assertEqual(property_record.availability_status, "Unavailable")
        self.assertEqual(property_record.status, "Approved")

    def test_all_administrator_dashboard_routes_render_with_shared_mobile_navigation(self) -> None:
        landlord = self._user("Landlord", "+2348012345062")
        pending = self._property(landlord, "PROP-RESPONSIVE-PENDING", status="Pending")
        self._property(landlord, "PROP-RESPONSIVE-APPROVED", status="Approved")
        self._property(landlord, "PROP-RESPONSIVE-REJECTED", status="Rejected")
        self.db.commit()

        dashboard_routes = (
            "/admin",
            "/admin/properties",
            "/admin/data-review",
            "/admin/administrators",
            "/admin/interests",
            "/admin/accounts",
            "/admin/reviews",
            "/admin/approved-properties",
            "/admin/rejected-properties",
            f"/admin/properties/{pending.property_id}",
        )
        with self._admin_client(authenticated=True) as client:
            for route in dashboard_routes:
                with self.subTest(route=route):
                    response = client.get(route)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("admin-navigation.js", response.text)
                    self.assertIn("data-close-admin-navigation", response.text)

            data_review = client.get("/admin/data-review")
            navigation_script = client.get("/static/js/admin-navigation.js")

        self.assertIn("/static/css/properties.css", data_review.text)
        self.assertEqual(navigation_script.status_code, 200)
        self.assertIn('event.key === "Escape"', navigation_script.text)

    def test_available_areas_are_dynamic_deduplicated_and_only_eligible(self) -> None:
        landlord = self._user("Landlord", "+2348012345010")
        self._property(landlord, "PROP-AREA-1", location="Bodija")
        self._property(landlord, "PROP-AREA-2", location="bodija")
        self._property(landlord, "PROP-AREA-3", location="Akobo")
        self._property(landlord, "PROP-AREA-4", location="Rejected area", status="Rejected")
        unavailable = self._property(
            landlord, "PROP-AREA-5", location="Oluyole", availability="Unavailable"
        )
        self.db.commit()

        self.assertEqual(available_property_areas(self.db), [("Akobo", 1), ("Bodija", 2)])
        unavailable.availability_status = "Available"
        self.db.commit()
        self.assertEqual(
            available_property_areas(self.db),
            [("Akobo", 1), ("Bodija", 2), ("Oluyole", 1)],
        )

    def test_available_areas_and_property_matching_require_all_four_gates(self) -> None:
        landlord = self._user("Landlord", "+2348012345027")
        eligible = self._property(landlord, "PROP-GATE-ELIGIBLE", location="Jericho")
        needs_review = self._property(landlord, "PROP-GATE-REVIEW", location="Jericho")
        needs_review.data_review_status = "Needs Data Review"
        unconfirmed = self._property(landlord, "PROP-GATE-UNCONFIRMED", location="Jericho")
        unconfirmed.record_classification = "Unconfirmed"
        demonstration = self._property(landlord, "PROP-GATE-DEMO", location="Jericho")
        demonstration.record_classification = "Demonstration"
        rejected = self._property(landlord, "PROP-GATE-REJECTED", location="Jericho", status="Rejected")
        unavailable = self._property(landlord, "PROP-GATE-UNAVAILABLE", location="Jericho", availability="Unavailable")
        self.db.commit()

        self.assertEqual(available_property_areas(self.db), [("Jericho", 1)])
        matches = WhatsAppOnboardingEngine(self.db)._matching_properties(
            {"locations": ["Jericho"], "location": "Jericho", "maximum_budget": None, "budget_mode": "flexible"}
        )
        self.assertEqual([record.property_id for record in matches], [eligible.property_id])
        self.assertNotIn(needs_review, matches)
        self.assertNotIn(unconfirmed, matches)
        self.assertNotIn(demonstration, matches)
        self.assertNotIn(rejected, matches)
        self.assertNotIn(unavailable, matches)

    def test_new_property_data_review_defaults_are_restrictive(self) -> None:
        landlord = self._user("Landlord", "+2348012345022")
        property_record = Property(
            property_code="PROP-DATA-DEFAULT",
            submitter_id=landlord.user_id,
            address="1 Test Road",
            location="Bodija",
            rent_amount=Decimal("700000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            status="Approved",
            availability_status="Available",
        )
        self.db.add(property_record)
        self.db.commit()
        self.db.refresh(property_record)
        self.assertEqual(property_record.data_review_status, "Needs Data Review")
        self.assertEqual(property_record.record_classification, "Unconfirmed")
        self.assertEqual(available_property_areas(self.db), [])

    def test_data_review_admin_queue_and_filters_show_demo_warning(self) -> None:
        landlord = self._user("Landlord", "+2348012345023")
        property_record = self._property(landlord, "PROP-DATA-QUEUE")
        property_record.data_review_status = "Needs Data Review"
        property_record.record_classification = "Demonstration"
        self.db.commit()

        with self._admin_client(authenticated=True) as client:
            response = client.get("/admin/data-review")
            filtered = client.get(
                "/admin/data-review?review_status=Needs%20Data%20Review&classification=Demonstration&verification=Approved"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(filtered.status_code, 200)
        self.assertIn("PROP-DATA-QUEUE", filtered.text)
        self.assertIn("DEMONSTRATION — NOT A REAL PROPERTY", filtered.text)
        self.assertIn("Data-review status", filtered.text)
        self.assertIn("Supporting documents", filtered.text)

    def test_data_review_updates_are_audited_and_independent(self) -> None:
        landlord = self._user("Landlord", "+2348012345024")
        property_record = self._property(landlord, "PROP-DATA-UPDATE")
        with self._admin_client(authenticated=True) as client:
            genuine = client.post(
                f"/admin/properties/{property_record.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Needs Data Review",
                    "record_classification": "Genuine",
                    "reason": "Submitter identity and listing details checked.",
                },
            )
            ready = client.post(
                f"/admin/properties/{property_record.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Ready for Listing",
                    "record_classification": "Genuine",
                    "reason": "Required address, images and documents verified.",
                },
            )
            invalid = client.post(
                f"/admin/properties/{property_record.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Ready for Listing",
                    "record_classification": "Unconfirmed",
                    "reason": "This must be rejected.",
                },
            )

        self.assertEqual(genuine.status_code, 303)
        self.assertEqual(ready.status_code, 303)
        self.assertEqual(invalid.status_code, 400)
        self.db.refresh(property_record)
        self.assertEqual(property_record.data_review_status, "Ready for Listing")
        self.assertEqual(property_record.record_classification, "Genuine")
        self.assertEqual(property_record.status, "Approved")
        self.assertEqual(property_record.availability_status, "Available")
        history = self.db.scalars(
            select(PropertyDataReviewHistory)
            .where(PropertyDataReviewHistory.property_id == property_record.property_id)
            .order_by(PropertyDataReviewHistory.changed_at.asc())
        ).all()
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0].new_record_classification, "Genuine")
        self.assertEqual(history[0].new_data_review_status, "Needs Data Review")
        self.assertEqual(history[1].new_data_review_status, "Ready for Listing")
        self.assertEqual(history[1].administrator_id, self.admin.user_id)
        self.assertEqual(history[1].reason, "Required address, images and documents verified.")

    def test_ready_for_listing_requires_approved_genuine_and_demo_codes_are_locked(self) -> None:
        landlord = self._user("Landlord", "+2348012345038")
        pending = self._property(
            landlord, "PROP-DATA-REJECTED", status="Rejected"
        )
        demonstration = self._property(landlord, "PROP-0002")
        demonstration.record_classification = "Demonstration"
        self.db.commit()
        with self._admin_client(authenticated=True) as client:
            pending_ready = client.post(
                f"/admin/properties/{pending.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Ready for Listing",
                    "record_classification": "Genuine",
                    "reason": "Attempt must be blocked before verification.",
                },
            )
            demo_reclassify = client.post(
                f"/admin/properties/{demonstration.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Needs Data Review",
                    "record_classification": "Genuine",
                    "reason": "Demonstration identity must remain fixed.",
                },
            )
            demo_ready = client.post(
                f"/admin/properties/{demonstration.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Ready for Listing",
                    "record_classification": "Demonstration",
                    "reason": "A demo property must never be listed.",
                },
            )

        self.assertEqual(pending_ready.status_code, 400)
        self.assertEqual(demo_reclassify.status_code, 400)
        self.assertEqual(demo_ready.status_code, 400)
        self.db.refresh(pending)
        self.db.refresh(demonstration)
        self.assertEqual(pending.data_review_status, "Ready for Listing")
        self.assertEqual(pending.status, "Rejected")
        self.assertEqual(demonstration.record_classification, "Demonstration")
        self.assertEqual(demonstration.data_review_status, "Ready for Listing")

    def test_verification_decisions_change_only_verification_and_preserve_history(self) -> None:
        landlord = self._user("Landlord", "+2348012345039")
        rejected = self._property(
            landlord,
            "PROP-VERIFY-REOPEN",
            status="Rejected",
            availability="Unavailable",
        )
        rejected.data_review_status = "Needs Data Review"
        rejected.record_classification = "Unconfirmed"
        original_rejection = PropertyReview(
            property_id=rejected.property_id,
            administrator_id=self.admin.user_id,
            decision="Rejected",
            review_comment="Previous verification note.",
        )
        pending = self._property(
            landlord, "PROP-VERIFY-REJECT", status="Pending"
        )
        for record in (rejected, pending):
            self.db.add(
                PropertyImage(
                    property_id=record.property_id,
                    image_url="uploads/properties/review.jpg",
                )
            )
            self.db.add(
                SupportingDocument(
                    property_id=record.property_id,
                    document_type="Ownership Proof",
                    document_url="uploads/documents/review.pdf",
                )
            )
        self.db.add(original_rejection)
        self.db.commit()

        with patch.object(auth_routes, "send_whatsapp_message") as send_message:
            with self._admin_client(authenticated=True) as client:
                approval = client.post(
                    f"/admin/properties/{rejected.property_id}/review",
                    data={
                        "csrf_token": "test-token",
                        "decision": "Approved",
                        "review_comment": "Evidence confirmed by an administrator.",
                    },
                )
                rejection = client.post(
                    f"/admin/properties/{pending.property_id}/review",
                    data={
                        "csrf_token": "test-token",
                        "decision": "Rejected",
                        "review_comment": "The property details could not be confirmed.",
                    },
                )

        self.assertEqual(approval.status_code, 303)
        self.assertEqual(rejection.status_code, 303)
        self.assertEqual(send_message.call_count, 2)
        self.db.refresh(rejected)
        self.db.refresh(pending)
        self.assertEqual(rejected.status, "Approved")
        self.assertEqual(rejected.availability_status, "Unavailable")
        self.assertEqual(rejected.data_review_status, "Needs Data Review")
        self.assertEqual(rejected.record_classification, "Unconfirmed")
        self.assertEqual(pending.status, "Rejected")
        rejected_history = self.db.scalars(
            select(PropertyReview)
            .where(PropertyReview.property_id == rejected.property_id)
            .order_by(PropertyReview.reviewed_at.asc())
        ).all()
        self.assertEqual([event.decision for event in rejected_history], ["Rejected", "Approved"])
        self.assertEqual(rejected_history[0].review_comment, "Previous verification note.")
        self.assertEqual(rejected_history[1].administrator_id, self.admin.user_id)
        self.assertEqual(
            rejected_history[1].review_comment,
            "Evidence confirmed by an administrator.",
        )

    def test_data_review_rejects_bad_csrf_and_non_administrators(self) -> None:
        landlord = self._user("Landlord", "+2348012345025")
        property_record = self._property(landlord, "PROP-DATA-SECURITY")
        payload = {
            "csrf_token": "wrong-token",
            "data_review_status": "Needs Data Review",
            "record_classification": "Genuine",
            "reason": "Checked.",
        }
        with self._admin_client(authenticated=False) as anonymous:
            anonymous_response = anonymous.get("/admin/data-review")
        with self._admin_client(authenticated=True, user_id=landlord.user_id) as non_admin:
            non_admin_response = non_admin.get("/admin/data-review")
        with self._admin_client(authenticated=True) as admin_client:
            csrf_response = admin_client.post(
                f"/admin/properties/{property_record.property_id}/data-review",
                data=payload,
            )

        self.assertEqual(anonymous_response.status_code, 303)
        self.assertEqual(non_admin_response.status_code, 303)
        self.assertEqual(csrf_response.status_code, 403)
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(PropertyDataReviewHistory)),
            0,
        )

    def test_inactive_administrator_cannot_open_data_review(self) -> None:
        self.admin.is_active = False
        self.db.commit()
        with self._admin_client(authenticated=True) as client:
            response = client.get("/admin/data-review")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin/login")

    def test_failed_data_review_history_insert_rolls_back_property_change(self) -> None:
        landlord = self._user("Landlord", "+2348012345026")
        property_record = self._property(landlord, "PROP-DATA-ROLLBACK")
        self.db.execute(
            text(
                """CREATE TRIGGER fail_data_review_history
                   BEFORE INSERT ON property_data_review_history
                   BEGIN SELECT RAISE(ABORT, 'history unavailable'); END"""
            )
        )
        self.db.commit()
        with self._admin_client(authenticated=True) as client:
            response = client.post(
                f"/admin/properties/{property_record.property_id}/data-review",
                data={
                    "csrf_token": "test-token",
                    "data_review_status": "Needs Data Review",
                    "record_classification": "Unconfirmed",
                    "reason": "Test transaction rollback.",
                },
            )
        self.assertEqual(response.status_code, 500)
        self.db.refresh(property_record)
        self.assertEqual(property_record.data_review_status, "Ready for Listing")
        self.assertEqual(property_record.record_classification, "Genuine")
        self.assertEqual(
            self.db.scalar(select(func.count()).select_from(PropertyDataReviewHistory)),
            0,
        )

    def test_initial_greeting_hides_inventory_until_renter_selection(self) -> None:
        landlord = self._user("Landlord", "+2348012345020")
        self._property(landlord, "PROP-GREETING", location="Challenge")
        self.db.commit()
        phone = "+2348012345021"
        bot = WhatsAppOnboardingEngine(self.db)

        welcome = bot.handle_text(phone, f"{phone}@c.us", "Hi")
        self.assertIn("I'm looking for a property (Renter)", welcome)
        self.assertNotIn("Challenge", welcome)
        self.assertNotIn("Akobo", welcome)
        renter_welcome = bot.handle_text(phone, f"{phone}@c.us", "1")
        self.assertIn("Challenge — 1 available property", renter_welcome)
        self.assertNotIn("Akobo", renter_welcome)
        response = bot.handle_text(phone, f"{phone}@c.us", "Orita").casefold()
        self.assertIn("maximum budget", response)
        response = bot.handle_text(phone, f"{phone}@c.us", "My budget is open").casefold()
        self.assertIn("type of property", response)
        response = bot.handle_text(phone, f"{phone}@c.us", "Apartment").casefold()
        self.assertIn("bedroom", response)
        session = self.db.scalar(
            select(AccountRegistrationSession).where(AccountRegistrationSession.phone_number == phone)
        )
        self.assertEqual(session.current_step, "renter_bedrooms")
        self.assertEqual(json.loads(session.collected_data)["location"], "Orita")

    def test_area_discovery_explains_when_no_properties_are_available(self) -> None:
        phone = "+2348012345029"
        reply = WhatsAppOnboardingEngine(self.db).handle_text(
            phone, f"{phone}@c.us", "What areas do you have apartments?"
        )
        self.assertIn("no approved, available and reviewed properties", reply.casefold())
        self.assertIn("type any area to search", reply.casefold())
        self.assertNotIn("Reply with 1, 2 or 3", reply)

    def test_property_availability_changes_without_changing_verification_status(self) -> None:
        landlord = self._user("Landlord", "+2348012345030")
        property_record = self._property(
            landlord, "PROP-AVAILABILITY", status="Rejected"
        )
        self.db.commit()
        response = asyncio.run(
            admin_features.update_property_availability(
                property_record.property_id,
                make_request(
                    f"/admin/properties/{property_record.property_id}/availability",
                    {"csrf_token": "test-token", "availability_status": "Unavailable"},
                ),
                self.db,
                self.admin,
            )
        )
        self.assertEqual(response.status_code, 303)
        self.db.refresh(property_record)
        self.assertEqual(property_record.availability_status, "Unavailable")
        self.assertEqual(property_record.status, "Rejected")
        self.assertEqual(available_property_areas(self.db), [])

    def _interest_session(self, phone: str, property_record: Property) -> AccountRegistrationSession:
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone,
            whatsapp_chat_id=f"{phone}@c.us",
            current_step="menu",
            collected_data=json.dumps(
                {
                    "last_search_property_ids": [property_record.property_id],
                    "selected_property_id": property_record.property_id,
                    "result_menu_stage": "results",
                }
            ),
            updated_at=datetime.now(timezone.utc),
        )
        self.db.add(session)
        self.db.commit()
        return session

    def test_interest_is_linked_and_notification_failure_keeps_the_request(self) -> None:
        agent = self._user(
            "Agent",
            "+2348012345040",
            consent=True,
            phone_verified=True,
        )
        renter = self._user("Tenant", "+2348012345041")
        property_record = self._property(agent, "PROP-9901")
        self._interest_session(renter.phone_number, property_record)

        first_reply = property_interest.handle_interest_message(
            self.db, renter.phone_number, f"YES {property_record.property_code}"
        )
        self.assertIn("Would you like us to connect", first_reply)
        interest = self.db.scalar(select(PropertyInterest))
        self.assertEqual(interest.property_id, property_record.property_id)
        self.assertEqual(interest.renter_user_id, renter.user_id)
        self.assertEqual(interest.contact_user_id, agent.user_id)

        with patch.object(
            property_interest,
            "send_whatsapp_message",
            side_effect=RuntimeError("OpenWA unavailable"),
        ) as notify:
            reply = property_interest.handle_interest_message(
                self.db, renter.phone_number, "Yes"
            )
            self.assertIn("request is recorded", reply)
            retry_reply = property_interest.handle_interest_message(
                self.db, renter.phone_number, f"YES {property_record.property_code}"
            )
            self.assertIn("already recorded", retry_reply)
            notify.assert_called_once()

        self.db.refresh(interest)
        self.assertTrue(interest.contact_requested)
        self.assertEqual(interest.status, "Pending")
        self.assertEqual(interest.notification_status, "Failed")
        self.assertEqual(self.db.scalar(select(func.count()).select_from(PropertyInterest)), 1)

    def test_contact_request_without_verified_consent_is_saved_for_admin_follow_up(self) -> None:
        landlord = self._user("Landlord", "+2348012345050", consent=False)
        renter = self._user("Tenant", "+2348012345051")
        property_record = self._property(landlord, "PROP-9902")
        self._interest_session(renter.phone_number, property_record)
        property_interest.handle_interest_message(
            self.db, renter.phone_number, f"YES {property_record.property_code}"
        )
        with patch.object(property_interest, "send_whatsapp_message") as notify:
            reply = property_interest.handle_interest_message(self.db, renter.phone_number, "YES")
        interest = self.db.scalar(select(PropertyInterest))
        self.assertIn("administrator will coordinate", reply.casefold())
        self.assertTrue(interest.contact_requested)
        self.assertEqual(interest.notification_status, "Unavailable")
        notify.assert_not_called()

    def test_interest_and_introduction_recheck_current_data_review_eligibility(self) -> None:
        landlord = self._user("Landlord", "+2348012345052", consent=True, phone_verified=True)
        renter = self._user("Tenant", "+2348012345053")
        property_record = self._property(landlord, "PROP-9904")
        self._interest_session(renter.phone_number, property_record)

        property_record.data_review_status = "Needs Data Review"
        self.db.commit()
        hidden_reply = property_interest.handle_interest_message(
            self.db, renter.phone_number, f"YES {property_record.property_code}"
        )
        self.assertIn("no longer available", hidden_reply.casefold())
        self.assertEqual(self.db.scalar(select(func.count()).select_from(PropertyInterest)), 0)

        property_record.data_review_status = "Ready for Listing"
        property_record.record_classification = "Genuine"
        self.db.commit()
        property_interest.handle_interest_message(
            self.db, renter.phone_number, f"YES {property_record.property_code}"
        )
        interest = self.db.scalar(select(PropertyInterest))
        property_record.record_classification = "Unconfirmed"
        self.db.commit()
        with patch.object(property_interest, "send_whatsapp_message") as notify:
            response = property_interest.handle_interest_message(
                self.db, renter.phone_number, "YES"
            )
        self.assertIn("no introduction was requested", response.casefold())
        self.db.refresh(interest)
        self.assertFalse(interest.contact_requested)
        notify.assert_not_called()

    def test_renter_can_answer_yes_for_a_single_search_result(self) -> None:
        landlord = self._user("Landlord", "+2348012345080")
        property_record = self._property(landlord, "PROP-9903", location="Bodija")
        phone = "+2348012345081"
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=phone,
            whatsapp_chat_id=f"{phone}@c.us",
            current_step="renter_facilities",
            collected_data="{}",
            updated_at=datetime.now(timezone.utc),
        )
        self.db.add(session)
        self.db.commit()
        result_message = WhatsAppOnboardingEngine(self.db)._complete_search(
            session,
            phone,
            {
                "location": "Bodija",
                "locations": ["Bodija"],
                "maximum_budget": "1000000",
                "rent_period": "Yearly",
                "property_type": None,
                "bedrooms": None,
                "facilities": None,
            },
            public_base_url="",
        )
        self.assertIn("Interested? Reply YES", result_message)
        self.db.refresh(session)
        state = json.loads(session.collected_data)
        self.assertEqual(state["selected_property_id"], property_record.property_id)
        reply = property_interest.handle_interest_message(self.db, phone, "Yes")
        self.assertIn("Thanks for your interest", reply)
        self.assertEqual(self.db.scalar(select(func.count()).select_from(PropertyInterest)), 1)


class AdministratorMigrationTests(unittest.TestCase):
    def test_migration_preserves_existing_admin_and_adds_unique_normalized_email_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rentalverify-admin-migration-") as folder:
            path = Path(folder) / "legacy.sqlite"
            connection = sqlite3.connect(path)
            connection.execute(
                "CREATE TABLE users (user_id TEXT PRIMARY KEY, user_role TEXT, email TEXT)"
            )
            connection.execute(
                "INSERT INTO users (user_id, user_role, email) VALUES ('admin-1', 'Administrator', 'Supervisor@example.test')"
            )
            connection.commit()
            connection.close()

            with patch.object(database, "DATABASE_PATH", path):
                database._migrate_administrator_accounts()

            connection = sqlite3.connect(path)
            try:
                active, = connection.execute(
                    "SELECT is_active FROM users WHERE user_id='admin-1'"
                ).fetchone()
                self.assertEqual(active, 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        "INSERT INTO users (user_id, user_role, email, is_active) VALUES ('admin-2', 'Administrator', ' supervisor@EXAMPLE.test ', 1)"
                    )
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
