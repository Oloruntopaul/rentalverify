"""Image upload validation against a disposable SQLite database and folder."""

import io
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Property, User
from app.services import image_upload
from app.services.image_upload import ImageUploadError, save_property_image


class ImageUploadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="rentalverify-image-upload-test-"
        )
        self.root = Path(self.temp_dir.name).resolve()
        self.engine = create_engine(
            f"sqlite:///{(self.root / 'image-upload.sqlite').as_posix()}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.upload_dir = self.root / "uploads" / "properties"
        self.upload_dir_patch = patch.object(
            image_upload, "UPLOAD_DIR", self.upload_dir
        )
        self.upload_dir_patch.start()

        owner = User(
            full_name="Image Upload Test Owner",
            phone_number="+2348015550031",
            user_role="Landlord",
            account_status="Approved",
        )
        property_record = Property(
            property_code="PROP-IMAGE-UPLOAD-TEST",
            submitter=owner,
            address="1 Test Street",
            location="Bodija",
            rent_amount=Decimal("700000"),
            rent_period="Yearly",
            property_type="Flat",
            bedrooms=2,
            status="Pending",
            availability_status="Unavailable",
        )
        self.db.add(property_record)
        self.db.commit()
        self.property_id = property_record.property_id

    def tearDown(self) -> None:
        self.upload_dir_patch.stop()
        self.db.close()
        self.engine.dispose()
        self.temp_dir.cleanup()

    @staticmethod
    def create_test_image() -> bytes:
        buffer = io.BytesIO()
        image = Image.new("RGB", (100, 100), color="blue")
        image.save(buffer, format="JPEG")
        return buffer.getvalue()

    def test_rejects_empty_image(self) -> None:
        with self.assertRaises(ImageUploadError):
            save_property_image(None, "test-id", b"")

    def test_rejects_invalid_image(self) -> None:
        with self.assertRaises(ImageUploadError):
            save_property_image(None, "test-id", b"Not an image")

    def test_rejects_unsupported_format(self) -> None:
        buffer = io.BytesIO()
        Image.new("RGB", (100, 100)).save(buffer, format="BMP")

        with self.assertRaises(ImageUploadError):
            save_property_image(None, "test-id", buffer.getvalue())

    def test_saves_image_and_database_record(self) -> None:
        image_record = save_property_image(
            self.db,
            self.property_id,
            self.create_test_image(),
        )

        self.assertTrue(image_record.image_id)
        self.assertEqual(image_record.property_id, self.property_id)
        self.assertTrue((self.root / image_record.image_url).is_file())
        self.assertEqual(image_record.image_url.split("/")[-2], "properties")


if __name__ == "__main__":
    unittest.main()
