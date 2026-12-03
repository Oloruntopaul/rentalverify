
import io
import uuid
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session

from app.models import PropertyImage
from app.services.property_verification import (
    perceptual_hash,
    record_image_verification,
)


# Project root directory
BASE_DIR = Path(__file__).resolve().parents[2]

# Where property images will be stored
UPLOAD_DIR = BASE_DIR / "uploads" / "properties"

# Upload restrictions
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_IMAGES_PER_PROPERTY = 10

ALLOWED_FORMATS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}


class ImageUploadError(Exception):
    """Raised when a property image cannot be uploaded."""


def save_property_image(
    db: Session,
    property_id: int,
    image_bytes: bytes,
) -> PropertyImage:
    """
    Validate an image, save it locally and create its database record.
    """

    if not image_bytes:
        raise ImageUploadError("The uploaded image is empty.")

    if len(image_bytes) > MAX_IMAGE_SIZE:
        raise ImageUploadError("Image must not exceed 5 MB.")

    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            image_format = image.format

            if image_format not in ALLOWED_FORMATS:
                raise ImageUploadError(
                    "Only JPEG, PNG and WebP images are accepted."
                )

            image.verify()

        # Reopen after verify to ensure the image can be loaded.
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()

        try:
            image_hash = perceptual_hash(image_bytes)
        except Exception:
            # The valid photograph remains submittable, but its duplicate
            # check is explicitly recorded as unavailable.
            image_hash = None

    except UnidentifiedImageError as exc:
        raise ImageUploadError("The uploaded file is not a valid image.") from exc
    except OSError as exc:
        raise ImageUploadError("The image file is damaged or invalid.") from exc

    # Confirm that the property exists.
    from app.models import Property

    property_record = db.query(Property).filter(
        Property.property_id == property_id
    ).first()

    if property_record is None:
        raise ImageUploadError("Property not found.")

    # Enforce the maximum number of images.
    image_count = db.query(PropertyImage).filter(
        PropertyImage.property_id == property_id
    ).count()

    if image_count >= MAX_IMAGES_PER_PROPERTY:
        raise ImageUploadError("A property can have a maximum of 10 images.")

    extension = ALLOWED_FORMATS[image_format]
    filename = f"{uuid.uuid4().hex}{extension}"

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    file_path = UPLOAD_DIR / filename

    relative_path = f"uploads/properties/{filename}"

    try:
        file_path.write_bytes(image_bytes)

        image_record = PropertyImage(
            property_id=property_id,
            image_url=relative_path,
            perceptual_hash=image_hash,
        )

        db.add(image_record)
        db.flush()
        record_image_verification(db, image_record)
        db.commit()
        db.refresh(image_record)

        return image_record

    except Exception:
        db.rollback()

        # Avoid leaving an unreferenced file behind.
        if file_path.exists():
            file_path.unlink()

        raise
