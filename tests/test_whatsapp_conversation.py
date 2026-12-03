"""Temporary-SQLite tests for the local text-only submission engine."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from starlette.requests import Request
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.database import Base, PROJECT_ROOT
from fastapi import FastAPI, HTTPException
from app.models import AccountDocument, ConversationSession, Property, PropertyImage, PropertyReview, SupportingDocument, User
from app.routes import auth as auth_routes
from app.routes.auth import admin_account_document, admin_property_review, admin_supporting_document
from app.services.whatsapp_conversation import WhatsAppConversationEngine
from app.services.input_parsing import parse_bedroom_count


class WhatsAppConversationTests(unittest.TestCase):
    def test_submitter_role_and_shared_naira_parser_inputs(self) -> None:
        for value in ("Landlord", "As a landlord", "I am a landlord"):
            self.assertEqual(WhatsAppConversationEngine._normalize_role(value), "Landlord")
        for value in ("Agent", "As an agent", "I am an agent"):
            self.assertEqual(WhatsAppConversationEngine._normalize_role(value), "Agent")
        for value in ("1500000", "1,500,000", "₦1,500,000", "NGN 1,500,000", "#1,500,000", "#1,500,000.", "700k"):
            expected = Decimal("700000.00") if value == "700k" else Decimal("1500000.00")
            self.assertEqual(WhatsAppConversationEngine._rent_amount(value), expected)
        for value in ("0", "-1", "bad", "10,00", "10000000000"):
            self.assertIsNone(WhatsAppConversationEngine._rent_amount(value))
        for value in ("2", "2 bedrooms", "2 bedroom", "2-bed", "Two bedrooms"):
            self.assertEqual(parse_bedroom_count(value), 2)
        for value in ("-1", "31", "three room", "2 bedrooms please"):
            self.assertIsNone(parse_bedroom_count(value))

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-whatsapp-test-")
        self.database_path = Path(self.temp_dir.name) / "conversation-test.sqlite"
        self.engine = create_engine(
            f"sqlite:///{self.database_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.landlord = self._user("Landlord")
        self.agent = self._user("Agent")
        self.admin = self._user("Administrator")
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _user(self, role: str) -> User:
        user = User(
            full_name=f"Test {role}",
            phone_number=f"+2340000000{len(role):02d}{role[0].lower()}",
            email=None,
            user_role=role,
            account_status="Approved",
        )
        self.db.add(user)
        self.db.flush()
        return user

    def _complete_submission(self, user: User, role: str) -> Property:
        bot = WhatsAppConversationEngine(self.db)
        welcome = bot.start(user.user_id)
        self.assertIn("Welcome", welcome)
        self.assertIn("Landlord or an Agent", welcome)
        self.assertIn("street address", bot.handle_message(user.user_id, role))
        self.assertIn("neighbourhood", bot.handle_message(user.user_id, "15 Example Road"))
        self.assertIn("type of property", bot.handle_message(user.user_id, "Bodija"))
        self.assertIn("bedrooms", bot.handle_message(user.user_id, "Flat"))
        self.assertIn("bathrooms", bot.handle_message(user.user_id, "2"))
        rent_prompt = bot.handle_message(user.user_id, "2")
        self.assertIn("What is the yearly rental amount in naira?", rent_prompt)
        self.assertNotIn("monthly rent", rent_prompt.casefold())
        self.assertIn("describe the property", bot.handle_message(user.user_id, "₦1,200,000"))
        summary = bot.handle_message(user.user_id, "A bright flat near the main road.")
        self.assertIn("Bathrooms: 2", summary)
        self.assertIn("Yearly rent:", summary)
        self.assertIn("₦1200000.00", summary)
        self.assertIn("Reply Yes", summary)
        confirmation = bot.handle_message(user.user_id, "Yes")
        self.assertIn("submitted", confirmation)
        self.assertIn("Pending", confirmation)
        return self.db.scalar(select(Property).where(Property.submitter_id == user.user_id))

    def _add_review_files(self, prop: Property) -> None:
        self.db.add_all(
            [
                PropertyImage(
                    property_id=prop.property_id,
                    image_url="uploads/properties/test-review.jpg",
                ),
                SupportingDocument(
                    property_id=prop.property_id,
                    document_type="Ownership Proof",
                    document_url="uploads/documents/test-review.pdf",
                ),
            ]
        )
        self.db.commit()

    def test_landlord_and_agent_submissions_are_pending_and_linked(self) -> None:
        landlord_property = self._complete_submission(self.landlord, "Landlord")
        agent_property = self._complete_submission(self.agent, "Agent")

        self.assertEqual(landlord_property.submitter_id, self.landlord.user_id)
        self.assertEqual(agent_property.submitter_id, self.agent.user_id)
        self.assertEqual(landlord_property.status, "Pending")
        self.assertEqual(agent_property.status, "Pending")
        self.assertEqual(landlord_property.availability_status, "Unavailable")
        self.assertEqual(landlord_property.rent_period, "Yearly")
        self.assertEqual(landlord_property.rent_amount, Decimal("1200000.00"))
        self.assertIn("Bathrooms: 2", landlord_property.description)
        self.assertNotEqual(landlord_property.property_code, agent_property.property_code)
        self.assertEqual(len(self.db.scalars(select(Property)).all()), 2)

    def test_invalid_answers_keep_the_current_step(self) -> None:
        bot = WhatsAppConversationEngine(self.db)
        bot.start(self.landlord.user_id)
        self.assertIn("Landlord or Agent", bot.handle_message(self.landlord.user_id, "Owner"))
        self.assertIn("street address", bot.handle_message(self.landlord.user_id, "Landlord"))
        self.assertIn("neighbourhood", bot.handle_message(self.landlord.user_id, "15 Example Road"))
        self.assertIn("type of property", bot.handle_message(self.landlord.user_id, "Bodija"))
        self.assertIn("bedrooms", bot.handle_message(self.landlord.user_id, "Flat"))
        self.assertIn("whole number", bot.handle_message(self.landlord.user_id, "thirty one"))
        self.assertIn("whole number", bot.handle_message(self.landlord.user_id, "-1"))

        self.assertIn("bathrooms", bot.handle_message(self.landlord.user_id, "2"))
        invalid_bathroom = bot.handle_message(self.landlord.user_id, "two")
        self.assertIn("whole number", invalid_bathroom)
        self.assertIn("bathrooms", invalid_bathroom)
        self.assertIn("yearly rental amount", bot.handle_message(self.landlord.user_id, "2"))
        self.assertIn("positive numeric yearly rental amount", bot.handle_message(self.landlord.user_id, "free"))
        self.assertIn("positive numeric yearly rental amount", bot.handle_message(self.landlord.user_id, "0"))
        self.assertEqual(self.db.scalars(select(Property)).all(), [])

    def test_incomplete_conversation_resumes_after_engine_restart(self) -> None:
        first_engine = WhatsAppConversationEngine(self.db)
        first_engine.start(self.landlord.user_id)
        first_engine.handle_message(self.landlord.user_id, "Landlord")
        first_engine.handle_message(self.landlord.user_id, "15 Example Road")
        session_before = self.db.scalar(
            select(ConversationSession).where(ConversationSession.user_id == self.landlord.user_id)
        )

        restarted_engine = WhatsAppConversationEngine(self.db)
        response = restarted_engine.start(self.landlord.user_id)
        session_after = self.db.scalar(
            select(ConversationSession).where(ConversationSession.user_id == self.landlord.user_id)
        )
        self.assertIn("Welcome back", response)
        self.assertIn("neighbourhood", response)
        self.assertEqual(session_before.session_id, session_after.session_id)
        self.assertEqual(session_after.current_step, "location")

    def test_confirmation_cancellation_creates_no_property(self) -> None:
        bot = WhatsAppConversationEngine(self.db)
        bot.start(self.landlord.user_id)
        for answer in (
            "Landlord", "15 Example Road", "Bodija", "Flat", "2", "2", "250000", "A quiet flat."
        ):
            response = bot.handle_message(self.landlord.user_id, answer)
        self.assertIn("Reply Yes", response)
        cancelled = bot.handle_message(self.landlord.user_id, "No")
        self.assertIn("cancelled", cancelled)
        self.assertEqual(self.db.scalars(select(Property)).all(), [])

    def test_existing_administrator_review_still_approves_a_pending_property(self) -> None:
        prop = Property(
            property_code="PROP-TEST-REVIEW",
            submitter_id=self.landlord.user_id,
            address="1 Review Road",
            location="Akobo",
            rent_amount=Decimal("300000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            status="Pending",
            availability_status="Unavailable",
        )
        self.db.add(prop)
        self.db.commit()
        self._add_review_files(prop)

        response_body = b"csrf_token=test-token&decision=Approved&review_comment=Looks+good"
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": response_body, "more_body": False}
            return {"type": "http.disconnect"}

        request = Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": f"/admin/properties/{prop.property_id}/review",
                "raw_path": f"/admin/properties/{prop.property_id}/review".encode(),
                "query_string": b"",
                "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
                "client": ("127.0.0.1", 50000),
                "server": ("testserver", 80),
            },
            receive,
        )
        request.state.session = {"csrf_token": "test-token"}

        notifier = AsyncMock(return_value={})
        with patch("app.routes.auth.run_in_threadpool", notifier):
            response = asyncio.run(
                admin_property_review(request, prop.property_id, self.db, self.admin)
            )
        self.db.refresh(prop)
        review = self.db.scalar(select(PropertyReview).where(PropertyReview.property_id == prop.property_id))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(prop.status, "Approved")
        self.assertEqual(prop.availability_status, "Unavailable")
        self.assertIsNotNone(review)
        self.assertEqual(review.administrator_id, self.admin.user_id)
        notifier.assert_awaited_once()
        self.assertIn("PROP-TEST-REVIEW", notifier.await_args.args[2])

    def test_incomplete_property_is_hidden_from_review_queue_and_cannot_be_reviewed(self) -> None:
        prop = Property(
            property_code="PROP-INCOMPLETE-REVIEW",
            submitter_id=self.landlord.user_id,
            address="4 Waiting Road",
            location="Akobo",
            rent_amount=Decimal("300000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            status="Pending",
            availability_status="Unavailable",
        )
        self.db.add(prop)
        self.db.commit()

        app = FastAPI()
        app.include_router(auth_routes.router)
        app.mount("/static", StaticFiles(directory=PROJECT_ROOT / "app" / "static"), name="static")

        def request_for(path: str, body: bytes = b"") -> Request:
            received = False

            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            request = Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST" if body else "GET",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": b"",
                    "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
                    "client": ("127.0.0.1", 50000),
                    "server": ("testserver", 80),
                },
                receive,
            )
            request.scope["app"] = app
            request.state.session = {"csrf_token": "test-token"}
            return request

        queue_request = request_for("/admin/reviews")
        queue = asyncio.run(auth_routes.admin_pending_reviews(queue_request, self.db, self.admin))
        self.assertNotIn(prop, queue.context["properties"])

        review_request = request_for(
            f"/admin/properties/{prop.property_id}/review",
            b"csrf_token=test-token&decision=Approved&review_comment=Looks+good",
        )
        blocked = asyncio.run(
            admin_property_review(review_request, prop.property_id, self.db, self.admin)
        )
        self.assertEqual(blocked.status_code, 409)
        self.db.refresh(prop)
        self.assertEqual(prop.status, "Pending")

        self.db.add(
            PropertyImage(
                property_id=prop.property_id,
                image_url="uploads/properties/test-review.jpg",
            )
        )
        self.db.commit()
        queue_request = request_for("/admin/reviews")
        queue = asyncio.run(auth_routes.admin_pending_reviews(queue_request, self.db, self.admin))
        self.assertNotIn(prop, queue.context["properties"])
        self.db.add(
            SupportingDocument(
                property_id=prop.property_id,
                document_type="Ownership Proof",
                document_url="uploads/documents/test-review.pdf",
            )
        )
        self.db.commit()
        self.assertTrue(auth_routes._has_required_submission_files(self.db, prop.property_id))
        queue_request = request_for("/admin/reviews")
        queue = asyncio.run(auth_routes.admin_pending_reviews(queue_request, self.db, self.admin))
        self.assertIn(prop, queue.context["properties"])

    def test_agent_property_rejection_survives_failed_whatsapp_and_is_not_resent(self) -> None:
        prop = Property(
            property_code="PROP-AGENT-REJECT",
            submitter_id=self.agent.user_id,
            address="2 Agent Road",
            location="Akobo",
            rent_amount=Decimal("300000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            status="Pending",
            availability_status="Unavailable",
        )
        self.db.add(prop); self.db.commit()
        self._add_review_files(prop)
        notifier = AsyncMock(side_effect=RuntimeError("OpenWA unavailable"))

        def make_request():
            body = b"csrf_token=test-token&decision=Rejected&review_comment=Ownership+could+not+be+confirmed"
            received = False
            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type":"http.request", "body":body, "more_body":False}
                return {"type":"http.disconnect"}
            request = Request({
                "type":"http", "asgi":{"version":"3.0"}, "http_version":"1.1",
                "method":"POST", "scheme":"http", "path":f"/admin/properties/{prop.property_id}/review",
                "raw_path":f"/admin/properties/{prop.property_id}/review".encode(), "query_string":b"",
                "headers":[(b"content-type",b"application/x-www-form-urlencoded")],
                "client":("127.0.0.1",50000), "server":("testserver",80),
            }, receive)
            app = FastAPI()
            app.mount("/static", StaticFiles(directory=PROJECT_ROOT / "app" / "static"), name="static")
            request.scope["app"] = app
            request.state.session={"csrf_token":"test-token"}
            return request

        with patch("app.routes.auth.run_in_threadpool", notifier):
            first_request=make_request()
            first=asyncio.run(admin_property_review(first_request,prop.property_id,self.db,self.admin))
            self.db.refresh(prop)
            self.assertEqual(prop.status,"Rejected")
            self.assertIn("could not be delivered",first_request.state.session["review_notice"])
            self.assertIn("Ownership could not be confirmed", notifier.await_args.args[2])
            second=asyncio.run(admin_property_review(make_request(),prop.property_id,self.db,self.admin))
        self.assertEqual(first.status_code,303)
        self.assertEqual(second.status_code,409)
        notifier.assert_awaited_once()

    def test_admin_can_view_and_download_private_account_and_property_documents(self) -> None:
        root = Path(self.temp_dir.name) / "document-root"
        folder = root / "uploads" / "documents"
        folder.mkdir(parents=True)
        account_file = folder / "identity.png"
        property_file = folder / "ownership.pdf"
        account_file.write_bytes(b"image bytes")
        property_file.write_bytes(b"%PDF-sample")
        account_doc = AccountDocument(
            document_id=str(uuid.uuid4()), user_id=self.landlord.user_id,
            document_type="Identity Document", file_path="uploads/documents/identity.png",
            original_filename="id.png", mime_type="image/png", review_status="Pending",
            uploaded_at=datetime.now(timezone.utc),
        )
        prop = Property(
            property_code="PROP-PRIVATE-DOC", submitter_id=self.landlord.user_id,
            address="8 Secure Road", location="Bodija", rent_amount=Decimal("700000"),
            rent_period="Yearly", property_type="Flat", bedrooms=2,
            status="Pending", availability_status="Unavailable",
        )
        self.db.add_all([account_doc, prop]); self.db.commit()
        supporting = SupportingDocument(property_id=prop.property_id, document_type="Ownership Proof", document_url="uploads/documents/ownership.pdf")
        self.db.add(supporting); self.db.commit()
        with patch.object(auth_routes, "PROJECT_ROOT", root):
            account_response = asyncio.run(admin_account_document(account_doc.document_id, db=self.db, admin=self.admin))
            account_download = asyncio.run(admin_account_document(account_doc.document_id, download=True, db=self.db, admin=self.admin))
            property_response = asyncio.run(admin_supporting_document(supporting.document_id, db=self.db, admin=self.admin))
            self.assertEqual(Path(account_response.path), account_file)
            self.assertEqual(account_response.media_type, "image/png")
            self.assertEqual(account_download.headers["content-disposition"].split(";")[0], "attachment")
            self.assertEqual(Path(property_response.path), property_file)
            with self.assertRaises(HTTPException):
                bad = AccountDocument(
                    document_id=str(uuid.uuid4()), user_id=self.landlord.user_id,
                    document_type="Identity Document", file_path="../../outside.txt",
                    original_filename="bad.txt", mime_type="text/plain", review_status="Pending",
                    uploaded_at=datetime.now(timezone.utc),
                )
                self.db.add(bad); self.db.commit()
                asyncio.run(admin_account_document(bad.document_id, db=self.db, admin=self.admin))


if __name__ == "__main__":
    unittest.main()
