"""Isolated tests for renter result selection and safe photo loading."""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AccountRegistrationSession, Property, PropertyImage, SupportingDocument, User
from app.services import property_image_viewing as viewing


class PropertyImageViewingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-photo-viewing-test-")
        self.root = Path(self.temp_dir.name).resolve()
        self.engine = create_engine(
            f"sqlite:///{(self.root / 'photo-viewing.sqlite').as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.upload_root = self.root / "uploads" / "properties"
        self.image_root_patches = (
            patch.object(viewing, "PROJECT_ROOT", self.root),
            patch.object(viewing, "IMAGE_ROOT", self.upload_root.resolve()),
        )
        for patcher in self.image_root_patches:
            patcher.start()
        self.phone = "+2348012345678"
        self.owner = User(
            full_name="Photo Test Landlord",
            phone_number="+2348012345679",
            user_role="Landlord",
            account_status="Approved",
        )
        self.db.add(self.owner)
        self.db.commit()

    def tearDown(self) -> None:
        for patcher in reversed(self.image_root_patches):
            patcher.stop()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _property(self, code: str, *, status: str = "Approved", availability: str = "Available") -> Property:
        record = Property(
            property_code=code,
            submitter_id=self.owner.user_id,
            address=f"{code} Test Address",
            location="New Garage, Ibadan",
            rent_amount=Decimal("1500000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=3,
            status=status,
            availability_status=availability,
            data_review_status="Ready for Listing",
            record_classification="Genuine",
        )
        self.db.add(record)
        self.db.commit()
        return record

    def _image_bytes(self, color: str) -> bytes:
        path = self.root / f"{color}.jpg"
        Image.new("RGB", (64, 64), color=color).save(path, format="JPEG")
        data = path.read_bytes()
        path.unlink()
        return data

    def _store_image(
        self,
        record: Property,
        filename: str,
        content: bytes,
        *,
        created_at: datetime | None = None,
    ) -> PropertyImage:
        path = self.upload_root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        row = PropertyImage(
            property_id=record.property_id,
            image_url=f"uploads/properties/{filename}",
            created_at=created_at or datetime.now(timezone.utc),
        )
        self.db.add(row)
        self.db.commit()
        return row

    def _search_state(self, *records: Property) -> AccountRegistrationSession:
        session = AccountRegistrationSession(
            session_id=str(uuid.uuid4()),
            phone_number=self.phone,
            whatsapp_chat_id=f"{self.phone}@c.us",
            current_step="menu",
            collected_data=json.dumps(
                {
                    "last_search_property_ids": [record.property_id for record in records],
                    "result_menu_stage": "results",
                    "selected_property_id": None,
                    "current_property_index": None,
                    "photo_offset": 0,
                }
            ),
            updated_at=datetime.now(timezone.utc),
        )
        self.db.add(session)
        self.db.commit()
        return session

    def test_one_image_is_selected_by_the_result_menu_and_loaded(self) -> None:
        prop = self._property("PROP-9001")
        expected = self._store_image(prop, "one.jpg", self._image_bytes("red"))
        self._search_state(prop)

        selected = viewing.handle_image_request(self.db, self.phone, "1")
        batch = viewing.load_property_photo_batch(self.db, selected.property_id)

        self.assertEqual(selected.property_id, prop.property_id)
        self.assertEqual(batch.total, 1)
        self.assertEqual(batch.photos[0].image_id, expected.image_id)
        self.assertEqual(batch.photos[0].mime_type, "image/jpeg")
        self.assertIn("PROP-9001", batch.photos[0].caption)
        self.assertIn("Test Address", batch.photos[0].caption)

    def test_property_photos_are_hidden_when_data_review_or_classification_fails(self) -> None:
        prop = self._property("PROP-REVIEW-HIDDEN")
        self._store_image(prop, "review-hidden.jpg", self._image_bytes("red"))
        self._search_state(prop)

        prop.data_review_status = "Needs Data Review"
        self.db.commit()
        self.assertFalse(viewing.is_property_publicly_available(self.db, prop.property_id))
        self.assertFalse(viewing.load_property_photo_batch(self.db, prop.property_id).is_available)

        prop.data_review_status = "Ready for Listing"
        prop.record_classification = "Demonstration"
        self.db.commit()
        self.assertFalse(viewing.is_property_publicly_available(self.db, prop.property_id))
        self.assertFalse(viewing.load_property_photo_batch(self.db, prop.property_id).is_available)

    def test_multiple_results_require_a_choice_and_accept_displayed_number(self) -> None:
        first = self._property("PROP-9002")
        second = self._property("PROP-9003")
        self._store_image(first, "first.jpg", self._image_bytes("red"))
        self._store_image(second, "second.jpg", self._image_bytes("green"))
        self._search_state(first, second)

        prompt = viewing.handle_image_request(self.db, self.phone, "1")
        selected = viewing.handle_image_request(self.db, self.phone, "2")

        self.assertIsNone(prompt.property_id)
        self.assertIn("1. PROP-9002", prompt.reply)
        self.assertIn("2. PROP-9003", prompt.reply)
        self.assertEqual(selected.property_id, second.property_id)

    def test_property_reference_selects_only_a_latest_search_result(self) -> None:
        first = self._property("PROP-9004")
        second = self._property("PROP-9005")
        self._store_image(first, "four.jpg", self._image_bytes("red"))
        self._store_image(second, "five.jpg", self._image_bytes("blue"))
        self._search_state(first, second)

        selected = viewing.handle_image_request(self.db, self.phone, "PROP-9005")
        outside = viewing.handle_image_request(self.db, self.phone, "PROP-9999")

        self.assertEqual(selected.property_id, second.property_id)
        self.assertIsNone(outside.property_id)
        self.assertIn("latest results", outside.reply)

    def test_view_another_property_can_be_selected_by_reference(self) -> None:
        first = self._property("PROP-9006")
        second = self._property("PROP-9007")
        self._search_state(first, second)

        prompt = viewing.handle_image_request(self.db, self.phone, "2")
        card = viewing.handle_image_request(self.db, self.phone, "PROP-9007")
        photo_action = viewing.handle_image_request(self.db, self.phone, "1")

        self.assertIn("Which property would you like to open?", prompt.reply)
        self.assertIn("PROP-9007", card.reply)
        self.assertEqual(photo_action.property_id, second.property_id)

    def test_property_without_images_returns_empty_batch(self) -> None:
        prop = self._property("PROP-9008")
        self._search_state(prop)

        selected = viewing.handle_image_request(self.db, self.phone, "1")
        batch = viewing.load_property_photo_batch(self.db, selected.property_id)

        self.assertTrue(batch.is_available)
        self.assertEqual(batch.total, 0)
        self.assertEqual(batch.photos, ())
        self.assertIn("no readable property photos", viewing.photo_delivery_reply(batch, sent_count=0))

    def test_missing_and_invalid_files_are_skipped_safely(self) -> None:
        prop = self._property("PROP-9009")
        self.db.add_all(
            [
                PropertyImage(property_id=prop.property_id, image_url="uploads/properties/missing.jpg"),
                PropertyImage(property_id=prop.property_id, image_url="uploads/properties/invalid.jpg"),
            ]
        )
        self.db.commit()
        self.upload_root.mkdir(parents=True, exist_ok=True)
        (self.upload_root / "invalid.jpg").write_bytes(b"not an image")

        batch = viewing.load_property_photo_batch(self.db, prop.property_id)

        self.assertTrue(batch.is_available)
        self.assertEqual(batch.total, 0)
        self.assertEqual(batch.skipped_files, 2)

    def test_multiple_photos_are_ordered_batched_and_exact_duplicates_removed(self) -> None:
        prop = self._property("PROP-9010")
        now = datetime.now(timezone.utc)
        first = self._image_bytes("red")
        second = self._image_bytes("green")
        third = self._image_bytes("blue")
        fourth = self._image_bytes("yellow")
        self._store_image(prop, "first.jpg", first, created_at=now)
        self._store_image(prop, "duplicate.jpg", first, created_at=now + timedelta(seconds=1))
        self._store_image(prop, "second.jpg", second, created_at=now + timedelta(seconds=2))
        self._store_image(prop, "third.jpg", third, created_at=now + timedelta(seconds=3))
        self._store_image(prop, "fourth.jpg", fourth, created_at=now + timedelta(seconds=4))

        first_batch = viewing.load_property_photo_batch(self.db, prop.property_id)
        second_batch = viewing.load_property_photo_batch(self.db, prop.property_id, offset=3)

        self.assertEqual(first_batch.total, 4)
        self.assertEqual(len(first_batch.photos), 3)
        self.assertEqual(len(second_batch.photos), 1)
        self.assertEqual(first_batch.photos[0].content, first)
        self.assertEqual(second_batch.photos[0].content, fourth)

    def test_changed_status_blocks_a_selection(self) -> None:
        prop = self._property("PROP-9011")
        self._store_image(prop, "eleven.jpg", self._image_bytes("red"))
        self._search_state(prop)
        prop.status = "Rejected"
        self.db.commit()

        result = viewing.handle_image_request(self.db, self.phone, "PROP-9011")
        batch = viewing.load_property_photo_batch(self.db, prop.property_id)

        self.assertIsNone(result.property_id)
        self.assertIn("no longer Approved and Available", result.reply)
        self.assertFalse(batch.is_available)

    def test_private_supporting_documents_are_never_in_photo_batches(self) -> None:
        prop = self._property("PROP-9012")
        private_dir = self.root / "uploads" / "documents"
        private_dir.mkdir(parents=True, exist_ok=True)
        (private_dir / "private.pdf").write_bytes(b"%PDF-1.4 test")
        self.db.add(
            SupportingDocument(
                property_id=prop.property_id,
                document_type="Ownership Proof",
                document_url="uploads/documents/private.pdf",
            )
        )
        self.db.commit()

        batch = viewing.load_property_photo_batch(self.db, prop.property_id)

        self.assertEqual(batch.total, 0)
        self.assertEqual(batch.photos, ())

    def test_search_and_main_menu_choices_leave_result_state_intentionally(self) -> None:
        prop = self._property("PROP-9013")
        state = self._search_state(prop)

        search = viewing.handle_image_request(self.db, self.phone, "3")
        self.assertEqual(search.reply, "Which area or neighbourhood are you looking in? You can also describe your preferences in one message.")
        self.db.refresh(state)
        self.assertEqual(state.current_step, "renter_location")

        state.current_step = "menu"
        state.collected_data = json.dumps({"last_search_property_ids": [prop.property_id], "result_menu_stage": "results"})
        self.db.commit()
        menu = viewing.handle_image_request(self.db, self.phone, "4")
        self.db.refresh(state)
        self.assertIn("Welcome to RentalVerify", menu.reply)
        self.assertEqual(json.loads(state.collected_data), {})


if __name__ == "__main__":
    unittest.main()
