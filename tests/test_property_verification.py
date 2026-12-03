"""Tests for document OCR, image comparison, and admin summaries."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models import (
    AccountDocument,
    Property,
    PropertyImage,
    PropertyVerificationCheck,
    SupportingDocument,
    User,
)
from app.services import image_upload
from app.services import document_upload
from app.services import property_verification as verification
from app.services.property_verification import (
    build_ai_verification_summary,
    extract_document_text,
    verify_property,
)


class PropertyVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="rentalverify-verification-test-")
        self.root = Path(self.temp_dir.name)
        self.engine = create_engine(
            f"sqlite:///{(self.root / 'verification.sqlite').as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.upload_dir = self.root / "uploads" / "properties"
        self.image_upload_patch = patch.object(
            image_upload, "UPLOAD_DIR", self.upload_dir
        )
        self.image_upload_patch.start()

    def tearDown(self) -> None:
        self.image_upload_patch.stop()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _user(self, phone: str = "+2348015550001") -> User:
        user = User(
            full_name="Alex Example",
            phone_number=phone,
            email=None,
            user_role="Landlord",
            account_status="Approved",
        )
        self.db.add(user)
        self.db.commit()
        return user

    def _property(
        self,
        owner: User,
        code: str = "PROP-VERIFY",
        *,
        address: str = "15 Example Road",
    ) -> Property:
        property_record = Property(
            property_code=code,
            submitter_id=owner.user_id,
            address=address,
            location="Bodija",
            rent_amount=Decimal("700000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            facilities="Parking",
            description="Sample listing",
            status="Pending",
            availability_status="Unavailable",
        )
        self.db.add(property_record)
        self.db.commit()
        return property_record

    @staticmethod
    def _mock_gemini_response(text: str):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": text}]}}
            ]
        }
        return response

    def test_ocr_uses_configured_gemini_vision_model_with_inline_document(self) -> None:
        sample = b"sample document bytes"
        response = self._mock_gemini_response("Name: Alex Example\nAddress: 15 Example Road")
        with patch.object(verification.requests, "post", return_value=response) as post:
            result = extract_document_text(
                sample,
                "application/pdf",
                api_key="test-key-do-not-log",
                model="configured-vision-model",
            )

        self.assertEqual(result.status, "Text Extracted")
        self.assertIn("Alex Example", result.text)
        self.assertIn("does not prove authenticity", result.details)
        url, = post.call_args.args
        self.assertIn("configured-vision-model:generateContent", url)
        self.assertNotIn("test-key-do-not-log", url)
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], "test-key-do-not-log")
        parts = post.call_args.kwargs["json"]["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "application/pdf")
        self.assertEqual(parts[1]["inline_data"]["data"], "c2FtcGxlIGRvY3VtZW50IGJ5dGVz")
        self.assertNotIn("Alex Example", parts[0]["text"])

    def test_missing_gemini_configuration_returns_unavailable_without_calling_api(self) -> None:
        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "", "GEMINI_OCR_MODEL": "", "GEMINI_MODEL": ""},
            clear=True,
        ), patch.object(verification.requests, "post") as post:
            result = extract_document_text(b"document", "image/png")

        self.assertEqual(result.status, "Unavailable")
        self.assertIn("No text was extracted", result.details)
        post.assert_not_called()

    def test_gemini_error_does_not_leak_document_or_service_error(self) -> None:
        with patch.object(
            verification.requests,
            "post",
            side_effect=verification.requests.ConnectionError("private document payload"),
        ):
            result = extract_document_text(
                b"sensitive identity data",
                "image/jpeg",
                api_key="test-key",
                model="configured-model",
            )

        self.assertEqual(result.status, "Unavailable")
        self.assertIn("No text was extracted", result.details)
        self.assertNotIn("private document payload", result.details)
        self.assertNotIn("sensitive identity data", result.details)

    def test_ocr_handles_empty_and_unsupported_documents_without_inventing_text(self) -> None:
        empty = extract_document_text(
            b"",
            "application/pdf",
            api_key="test-key",
            model="configured-model",
        )
        unsupported = extract_document_text(
            b"not a document",
            "application/octet-stream",
            api_key="test-key",
            model="configured-model",
        )
        self.assertEqual(empty.status, "No Readable Text")
        self.assertEqual(empty.text, "")
        self.assertEqual(unsupported.status, "Unavailable")
        self.assertEqual(unsupported.text, "")

    def test_stored_identity_and_ownership_documents_create_admin_ocr_checks(self) -> None:
        owner = self._user()
        property_record = self._property(owner)
        identity_path = self.root / "uploads" / "account_documents" / "identity.pdf"
        ownership_path = self.root / "uploads" / "documents" / "ownership.pdf"
        identity_path.parent.mkdir(parents=True, exist_ok=True)
        ownership_path.parent.mkdir(parents=True, exist_ok=True)
        identity_path.write_bytes(b"identity document")
        ownership_path.write_bytes(b"ownership document")
        account_doc = AccountDocument(
            document_id="identity-doc-id",
            user_id=owner.user_id,
            document_type="Identity Document",
            file_path="uploads/account_documents/identity.pdf",
            original_filename="identity.pdf",
            mime_type="application/pdf",
            review_status="Pending",
            uploaded_at=datetime.now(timezone.utc),
        )
        supporting_doc = SupportingDocument(
            property_id=property_record.property_id,
            document_type="Ownership Proof",
            document_url="uploads/documents/ownership.pdf",
        )
        self.db.add_all([account_doc, supporting_doc])
        self.db.commit()

        gemini_response = self._mock_gemini_response("Alex Example\nIdentity No: 12345")
        ownership_response = self._mock_gemini_response(
            "Property Address: 15 Example Road\nTitle number: ABC 123"
        )
        with (
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "test-only-key",
                    "GEMINI_OCR_MODEL": "test-vision-model",
                },
            ),
            patch.object(verification, "PROJECT_ROOT", self.root),
            patch.object(verification, "UPLOAD_ROOT", self.root / "uploads"),
            patch.object(
                verification.requests,
                "post",
                side_effect=[gemini_response, ownership_response],
            ) as post,
        ):
            summary = verify_property(self.db, property_record.property_id)

        checks = self.db.scalars(
            select(PropertyVerificationCheck).where(
                PropertyVerificationCheck.property_id == property_record.property_id,
                PropertyVerificationCheck.check_type == "Document OCR",
            )
        ).all()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(len(checks), 2)
        self.assertTrue(all(check.check_result == "Text Extracted" for check in checks))
        self.assertTrue(any("Identity Document" in check.check_details for check in checks))
        self.assertTrue(any("Ownership Proof" in check.check_details for check in checks))
        self.assertIn("Verified facts (RentalVerify records)", summary)
        self.assertIn("Extracted text (OCR only)", summary)
        self.assertIn("Possible concerns", summary)
        self.assertIn("Unavailable evidence", summary)
        self.assertIn("Recommended manual verification", summary)
        self.assertNotIn("not found verbatim", summary)
        self.assertEqual(property_record.status, "Pending")
        self.assertEqual(property_record.ai_verification_summary, summary)

        # Successful OCR records are reused instead of spending credits again.
        with patch.object(verification.requests, "post") as post_again:
            verify_property(self.db, property_record.property_id)
        post_again.assert_not_called()
        self.assertEqual(
            self.db.scalars(
                select(PropertyVerificationCheck).where(
                    PropertyVerificationCheck.property_id == property_record.property_id,
                    PropertyVerificationCheck.check_type == "Document OCR",
                )
            ).all(),
            checks,
        )

    def test_missing_file_and_missing_credentials_are_marked_unavailable(self) -> None:
        owner = self._user("+2348015550002")
        property_record = self._property(owner, "PROP-OCR-UNAVAILABLE")
        document = SupportingDocument(
            property_id=property_record.property_id,
            document_type="Ownership Proof",
            document_url="uploads/documents/missing.pdf",
        )
        self.db.add(document)
        self.db.commit()
        with (
            patch.object(verification, "PROJECT_ROOT", self.root),
            patch.object(verification, "UPLOAD_ROOT", self.root / "uploads"),
            patch.object(verification.requests, "post") as post,
        ):
            summary = verify_property(self.db, property_record.property_id)

        check = self.db.scalar(
            select(PropertyVerificationCheck).where(
                PropertyVerificationCheck.property_id == property_record.property_id,
                PropertyVerificationCheck.check_type == "Document OCR",
            )
        )
        self.assertEqual(check.check_result, "No Readable Text")
        self.assertIn("OCR outcome: Unavailable.", check.check_details)
        self.assertIn("Document unavailable:", check.check_details)
        self.assertIn("Unavailable evidence", summary)
        self.assertIn("could not be found", summary)
        self.assertEqual(property_record.status, "Pending")
        post.assert_not_called()

    def test_uploaded_ownership_document_is_stored_linked_and_passed_to_ocr(self) -> None:
        owner = self._user("+2348015550012")
        property_record = self._property(owner, "PROP-UPLOADED-DOC")
        sample = self._pattern_image("checker")
        storage = self.root / "uploads" / "documents"
        with (
            patch.object(document_upload, "DOCUMENT_ROOT", storage),
            patch.object(document_upload, "PROJECT_ROOT", self.root),
        ):
            record = document_upload.save_property_document(
                self.db,
                property_record.property_id,
                "Ownership Proof",
                sample,
                "image/png",
            )

        stored_file = self.root / record.document_url
        self.assertTrue(stored_file.is_file())
        self.assertEqual(record.property_id, property_record.property_id)
        self.assertEqual(record.document_type, "Ownership Proof")

        with (
            patch.object(verification, "PROJECT_ROOT", self.root),
            patch.object(verification, "UPLOAD_ROOT", self.root / "uploads"),
            patch.object(
                verification,
                "extract_document_text",
                return_value=verification.OCRResult(
                    "Text Extracted", "Property Address: 15 Example Road"
                ),
            ) as ocr,
        ):
            summary = verify_property(self.db, property_record.property_id)

        ocr.assert_called_once_with(sample, "image/png")
        self.assertIn("text was extracted", summary)
        self.assertEqual(property_record.status, "Pending")

    def test_upload_rejects_unsupported_and_malformed_documents(self) -> None:
        with self.assertRaisesRegex(ValueError, "PDF, JPEG, PNG or WebP"):
            document_upload.save_document_bytes(b"text", "text/plain")
        with self.assertRaisesRegex(ValueError, "could not be validated"):
            document_upload.save_document_bytes(b"not a png", "image/png")

    def test_possible_duplicate_image_is_flagged_without_rejecting_property(self) -> None:
        first_owner = self._user("+2348015550003")
        second_owner = self._user("+2348015550004")
        third_owner = self._user("+2348015550005")
        first = self._property(first_owner, "PROP-HASH-A")
        second = self._property(second_owner, "PROP-HASH-B")
        third = self._property(third_owner, "PROP-HASH-C")

        first_image = image_upload.save_property_image(
            self.db, first.property_id, self._pattern_image("checker")
        )
        duplicate_image = image_upload.save_property_image(
            self.db, second.property_id, self._pattern_image("checker")
        )
        different_image = image_upload.save_property_image(
            self.db, third.property_id, self._pattern_image("split")
        )

        duplicate_check = self.db.scalar(
            select(PropertyVerificationCheck).where(
                PropertyVerificationCheck.property_id == second.property_id,
                PropertyVerificationCheck.check_type == "Duplicate Image",
            )
        )
        distinct_check = self.db.scalar(
            select(PropertyVerificationCheck).where(
                PropertyVerificationCheck.property_id == third.property_id,
                PropertyVerificationCheck.check_type == "Duplicate Image",
            )
        )
        self.assertEqual(duplicate_check.check_result, "Possible Duplicate")
        self.assertIn("PROP-HASH-A", duplicate_check.check_details)
        self.assertIn("does not reject", duplicate_check.check_details)
        self.assertEqual(distinct_check.check_result, "No Duplicate")
        self.assertTrue(first_image.perceptual_hash)
        self.assertTrue(duplicate_image.perceptual_hash)
        self.assertTrue(different_image.perceptual_hash)
        self.assertEqual(first.status, "Pending")
        self.assertEqual(second.status, "Pending")
        self.assertEqual(third.status, "Pending")

    def test_legacy_seed_hash_is_rebuilt_from_existing_sample_photo(self) -> None:
        first_owner = self._user("+2348015550010")
        second_owner = self._user("+2348015550011")
        first = self._property(first_owner, "PROP-LEGACY-SEED")
        second = self._property(second_owner, "PROP-NEW-UPLOAD")
        legacy_image = PropertyImage(
            property_id=first.property_id,
            image_url="sample/property_images/prop-0001-1.jpg",
            perceptual_hash="samplehash01",
        )
        self.db.add(legacy_image)
        self.db.commit()

        sample_photo = self._pattern_image("checker")
        with patch.object(
            verification,
            "_read_property_image",
            return_value=sample_photo,
        ) as read_photo:
            image_upload.save_property_image(
                self.db,
                second.property_id,
                sample_photo,
            )

        check = self.db.scalar(
            select(PropertyVerificationCheck).where(
                PropertyVerificationCheck.property_id == second.property_id,
                PropertyVerificationCheck.check_type == "Duplicate Image",
            )
        )
        self.assertEqual(read_photo.call_args.args[0], legacy_image.image_url)
        self.assertEqual(check.check_result, "Possible Duplicate")
        self.assertTrue(legacy_image.perceptual_hash)
        self.assertNotEqual(legacy_image.perceptual_hash, "samplehash01")

    def test_same_property_duplicate_is_flagged(self) -> None:
        owner = self._user("+2348015550013")
        property_record = self._property(owner, "PROP-SAME-PHOTO")
        image_upload.save_property_image(self.db, property_record.property_id, self._pattern_image("checker"))
        image_upload.save_property_image(self.db, property_record.property_id, self._pattern_image("checker"))
        checks = self.db.scalars(select(PropertyVerificationCheck).where(
            PropertyVerificationCheck.property_id == property_record.property_id,
            PropertyVerificationCheck.check_type == "Duplicate Image",
        ).order_by(PropertyVerificationCheck.checked_at)).all()
        self.assertEqual(len(checks), 2)
        self.assertEqual(checks[-1].check_result, "Possible Duplicate")
        self.assertIn("PROP-SAME-PHOTO", checks[-1].check_details)

    def test_hash_generation_failure_is_unavailable_not_no_duplicate(self) -> None:
        owner = self._user("+2348015550014")
        property_record = self._property(owner, "PROP-HASH-FAIL")
        with patch.object(image_upload, "perceptual_hash", side_effect=RuntimeError("hash failure")):
            image_upload.save_property_image(self.db, property_record.property_id, self._pattern_image("checker"))
        check = self.db.scalar(select(PropertyVerificationCheck).where(
            PropertyVerificationCheck.property_id == property_record.property_id,
            PropertyVerificationCheck.check_type == "Duplicate Image",
        ))
        self.assertEqual(check.check_result, "Unavailable")
        self.assertIn("comparison could not run", check.check_details)

    def test_visually_similar_image_is_flagged(self) -> None:
        owner_a = self._user("+2348015550015")
        owner_b = self._user("+2348015550016")
        first = self._property(owner_a, "PROP-VISUAL-A")
        second = self._property(owner_b, "PROP-VISUAL-B")
        original = Image.new("RGB", (128, 128), "white")
        draw = ImageDraw.Draw(original)
        draw.rectangle((20, 20, 80, 80), fill="black")
        changed = original.copy()
        ImageDraw.Draw(changed).point((120, 120), fill="black")
        def to_bytes(img):
            buf = io.BytesIO(); img.save(buf, format="PNG"); return buf.getvalue()
        image_upload.save_property_image(self.db, first.property_id, to_bytes(original))
        image_upload.save_property_image(self.db, second.property_id, to_bytes(changed))
        check = self.db.scalar(select(PropertyVerificationCheck).where(
            PropertyVerificationCheck.property_id == second.property_id,
            PropertyVerificationCheck.check_type == "Duplicate Image",
        ))
        self.assertEqual(check.check_result, "Possible Duplicate")

    def test_summary_reports_duplicates_missing_fields_and_manual_checks(self) -> None:
        owner = self._user("+2348015550006")
        property_record = self._property(
            owner,
            "PROP-SUMMARY",
            address="",
        )
        duplicate = PropertyVerificationCheck(
            property_id=property_record.property_id,
            check_type="Duplicate Image",
            check_result="Possible Duplicate",
            check_details="Possible match with PROP-OLD (perceptual distance 2).",
        )
        self.db.add(duplicate)
        self.db.commit()

        summary = build_ai_verification_summary(
            property_record,
            [duplicate],
            has_identity_document=False,
            has_ownership_document=False,
        )
        self.assertIn("Possible match with PROP-OLD", summary)
        self.assertIn("Missing or invalid listing information: address", summary)
        self.assertIn("No identity document is on file", summary)
        self.assertIn("No property ownership document is linked", summary)
        self.assertIn("Compare any possible duplicate photos manually", summary)
        self.assertEqual(property_record.status, "Pending")

    def test_summary_flags_an_address_not_found_in_ownership_ocr_as_a_possible_concern(self) -> None:
        owner = self._user("+2348015550007")
        property_record = self._property(owner, "PROP-ADDRESS-CHECK")
        ownership_check = PropertyVerificationCheck(
            property_id=property_record.property_id,
            check_type="Document OCR",
            check_result="Text Extracted",
            check_details=(
                "source=property:ownership-id; source: Ownership Proof document; "
                "Text Extracted.\nProperty Address: 99 Different Road"
            ),
        )

        summary = build_ai_verification_summary(
            property_record,
            [ownership_check],
            has_identity_document=True,
            has_ownership_document=True,
        )
        self.assertIn("Possible concerns", summary)
        self.assertIn("listing address was not found verbatim", summary)
        self.assertIn("Different formatting can cause this", summary)
        self.assertEqual(property_record.status, "Pending")

    @staticmethod
    def _pattern_image(pattern: str) -> bytes:
        image = Image.new("RGB", (64, 64), "white")
        draw = ImageDraw.Draw(image)
        if pattern == "checker":
            for y in range(0, 64, 8):
                for x in range(0, 64, 8):
                    if (x // 8 + y // 8) % 2:
                        draw.rectangle((x, y, x + 7, y + 7), fill="black")
        else:
            draw.rectangle((0, 0, 31, 63), fill="black")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
