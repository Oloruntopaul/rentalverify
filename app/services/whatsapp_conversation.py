
"""WhatsApp property submission conversation engine."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ConversationSession, Property, PropertyImage, PropertyReview, SupportingDocument, User
from app.services.image_upload import (
    ImageUploadError,
    save_property_image,
)
from app.services.property_verification import verify_property
from app.services.document_upload import save_property_document
from app.services.input_parsing import parse_naira_amount, parse_bedroom_count
from app.services.whatsapp_navigation import handle_navigation_command


PROCESS_TYPE = "Property submission"
TERMINAL_STEPS = {"completed", "cancelled"}
VALID_ROLES = {"Landlord", "Agent"}
YES_ANSWERS = {"yes", "y", "confirm", "1"}
NO_ANSWERS = {"no", "n", "cancel", "stop", "2"}


class WhatsAppConversationEngine:
    """Collect property details and photos through WhatsApp."""

    def __init__(self, db: Session):
        self.db = db

    def start(self, user_id: str) -> str:
        user = self._get_submitter(user_id)
        session = self._active_session(user.user_id)

        if session is not None:
            return (
                "Welcome back. I've saved your progress.\n\n"
                + self._prompt(session.current_step)
            )

        session = ConversationSession(
            user_id=user.user_id,
            process_type=PROCESS_TYPE,
            current_step="role",
            collected_data=json.dumps({}, ensure_ascii=False),
        )

        self.db.add(session)
        self.db.commit()

        return (
            "Welcome to RentalVerify property submission. "
            "I'll ask a few questions about your property.\n\n"
            "Are you submitting as a Landlord or an Agent?"
        )

    def handle_message(self, user_id: str, message: str) -> str:
        user = self._get_submitter(user_id)
        navigation_reply = handle_navigation_command(
            self.db,
            user.phone_number,
            f"{user.phone_number}@c.us",
            message,
            user_id=user.user_id,
        )
        if navigation_reply is not None:
            return navigation_reply

        session = self._active_session(user.user_id)

        answer = (message or "").strip()
        resubmit_match = re.fullmatch(
            r"(?:resubmit|update)\s+(PROP-\d+)", answer, flags=re.IGNORECASE
        )
        if resubmit_match:
            return self.start_resubmission(user.user_id, resubmit_match.group(1))

        if session is None:
            return self.start(user.user_id)

        if not answer:
            return (
                "Please send an answer.\n\n"
                + self._prompt(session.current_step)
            )

        try:
            data = json.loads(session.collected_data or "{}")
        except (TypeError, json.JSONDecodeError):
            data = {}

        step = session.current_step

        # Handle the final photo-upload stage.
        if step in {"images", "documents", "resubmission_documents"}:
            if answer.casefold() in {"done", "finish"}:
                if step == "resubmission_documents":
                    return self._complete_resubmission(user, session, data)

                property_id = data.get("property_id")

                if not property_id:
                    return (
                        "Property reference missing. "
                        "Please contact the administrator."
                    )

                image_count = self.db.query(PropertyImage).filter(
                    PropertyImage.property_id == property_id
                ).count()

                if image_count == 0:
                    return (
                        "Please send at least one property photo "
                        "before finishing. You can send up to 10 photos."
                    )

                supporting_count = self.db.query(SupportingDocument).filter(
                    SupportingDocument.property_id == property_id
                ).count()
                if step == "images":
                    session.current_step = "documents"
                    self.db.commit()
                    return (
                        "Photos received. Now send at least one ownership or authorisation document "
                        "as a PDF or image, captioned Ownership Proof, Agent Mandate or Utility bill. "
                        "Reply Done after the upload."
                    )
                if supporting_count == 0:
                    return "Please upload an ownership or authorisation document before finishing. Send the file again or caption it Ownership Proof, Agent Mandate or Utility bill."

                verify_property(self.db, property_id)
                session.current_step = "completed"
                self.db.commit()

                return (
                    f"Thank you. Your property {data['property_code']} "
                    f"has been submitted with {image_count} photo(s) "
                    "for administrator review. Its status is Pending."
                )

            return "Send a property photo or ownership document, or reply Done when uploads are complete."

        if step == "resubmission_details":
            if answer.casefold() in {"done", "finish"}:
                return "Please send the additional details requested by the administrator before replying Done."
            if len(answer) > 2000:
                return "Please keep your response to 2,000 characters or fewer."
            data["resubmission_response"] = answer
            session.current_step = "resubmission_documents"
            session.collected_data = json.dumps(data, ensure_ascii=False)
            self.db.commit()
            return (
                "Your response is saved. You can now send updated property photos or a supporting document, "
                "then reply Done to return the property for administrator review."
            )

        if step == "role":
            role = self._normalize_role(answer)

            if role is None:
                return (
                    "Please reply Landlord or Agent.\n\n"
                    "Are you submitting as a Landlord or an Agent?"
                )

            if role != user.user_role:
                return (
                    f"This account is registered as a {user.user_role}. "
                    f"Please reply {user.user_role} to continue, "
                    "or contact the administrator if that is wrong."
                )

            data["submitter_role"] = role
            next_step = "address"

        elif step == "address":
            if len(answer) > 300:
                return (
                    "Please keep the property address to 300 "
                    "characters or fewer.\n\n"
                    + self._prompt(step)
                )

            data["address"] = answer
            next_step = "location"

        elif step == "location":
            if len(answer) > 120:
                return (
                    "Please keep the location to 120 "
                    "characters or fewer.\n\n"
                    + self._prompt(step)
                )

            data["location"] = answer
            next_step = "property_type"

        elif step == "property_type":
            if len(answer) > 80:
                return (
                    "Please keep the property type to 80 "
                    "characters or fewer.\n\n"
                    + self._prompt(step)
                )

            data["property_type"] = answer
            next_step = "bedrooms"

        elif step == "bedrooms":
            value = parse_bedroom_count(answer)

            if value is None:
                return (
                    "Enter a whole number from 0 to 30 "
                    "for bedrooms.\n\n"
                    + self._prompt(step)
                )

            data["bedrooms"] = value
            next_step = "bathrooms"

        elif step == "bathrooms":
            value = self._bounded_integer(
                answer, minimum=0, maximum=30
            )

            if value is None:
                return (
                    "Enter a whole number from 0 to 30 "
                    "for bathrooms.\n\n"
                    + self._prompt(step)
                )

            data["bathrooms"] = value
            next_step = "rent_amount"

        elif step == "rent_amount":
            amount = self._rent_amount(answer)

            if amount is None:
                return (
                    "Enter a positive numeric yearly rental amount, "
                    "for example ₦1,200,000.\n\n"
                    + self._prompt(step)
                )

            data["rent_amount"] = str(amount)
            next_step = "description"

        elif step == "description":
            if len(answer) > 2000:
                return (
                    "Please keep the description to 2,000 "
                    "characters or fewer.\n\n"
                    + self._prompt(step)
                )

            data["description"] = answer

            session.collected_data = json.dumps(
                data, ensure_ascii=False
            )
            session.current_step = "confirmation"
            self.db.commit()

            return self._summary(data)

        elif step == "confirmation":
            normalized = answer.casefold()

            if normalized in NO_ANSWERS:
                session.current_step = "cancelled"
                session.collected_data = json.dumps(
                    data, ensure_ascii=False
                )
                self.db.commit()

                return (
                    "Your property submission was cancelled. "
                    "No property was created."
                )

            if normalized not in YES_ANSWERS:
                return (
                    "Reply Yes to submit this property, "
                    "or No to cancel.\n\n"
                    + self._summary(data)
                )

            prop = Property(
                property_code=self._next_property_code(),
                submitter_id=user.user_id,
                address=data["address"],
                location=data["location"],
                rent_amount=Decimal(data["rent_amount"]),
                rent_period="Yearly",
                property_type=data["property_type"],
                bedrooms=int(data["bedrooms"]),
                description=(
                    f"Bathrooms: {int(data['bathrooms'])}\n\n"
                    f"{data['description']}"
                ),
                status="Pending",
                availability_status="Unavailable",
            )

            self.db.add(prop)

            try:
                self.db.flush()

                data["property_id"] = prop.property_id
                data["property_code"] = prop.property_code

                session.current_step = "images"
                session.collected_data = json.dumps(
                    data, ensure_ascii=False
                )

                self.db.commit()

            except Exception:
                self.db.rollback()
                raise

            return (
                f"Your property has been saved and its submission "
                f"is Pending.\n"
                f"It will be submitted for admin review after you "
                f"finish uploading your photos.\n\n"
                f"Reference: {prop.property_code}.\n\n"
                "Now send your property photos one at a time. "
                "You can send up to 10 photos. "
                "After photos, send an Ownership Proof or Agent Mandate document."
            )

        else:
            return (
                "This conversation is no longer active. "
                "Send a new message to start again."
            )

        session.collected_data = json.dumps(
            data, ensure_ascii=False
        )
        session.current_step = next_step
        self.db.commit()

        return self._prompt(next_step)

    def handle_image(self, user_id: str, image_bytes: bytes) -> str:
        """Save an incoming WhatsApp image to the active property."""

        user = self._get_submitter(user_id)
        session = self._active_session(user.user_id)

        if session is None or session.current_step not in {"images", "resubmission_documents"}:
            return (
                "There is no active property photo upload. "
                "Please start a property submission first."
            )

        try:
            data = json.loads(session.collected_data or "{}")
        except (TypeError, json.JSONDecodeError):
            return (
                "I could not find your property submission. "
                "Please restart."
            )

        property_id = data.get("property_id")

        if not property_id:
            return (
                "Property reference missing. "
                "Please restart your submission."
            )

        property_record = self.db.get(Property, property_id)
        required_status = (
            "Pending"
            if session.current_step == "images"
            else "More Information Required"
        )
        if (
            property_record is None
            or property_record.submitter_id != user.user_id
            or property_record.status != required_status
        ):
            return (
                "This property photo upload is no longer active. "
                "Please restart your submission."
            )

        try:
            save_property_image(
                self.db,
                property_id,
                image_bytes,
            )
        except ImageUploadError as exc:
            return str(exc)

        image_count = self.db.query(PropertyImage).filter(
            PropertyImage.property_id == property_id
        ).count()

        return (
            f"Photo {image_count}/10 received successfully.\n"
            "Send another photo or reply Done to finish."
        )

    def has_active_image_upload(self, user_id: str) -> bool:
        """Check whether a photo belongs to an active pending submission."""
        user = self._get_submitter(user_id)
        session = self._active_session(user.user_id)
        if session is None or session.current_step not in {"images", "resubmission_documents"}:
            return False

        try:
            data = json.loads(session.collected_data or "{}")
        except (TypeError, json.JSONDecodeError):
            return False

        property_id = data.get("property_id")
        if not property_id:
            return False

        property_record = self.db.get(Property, property_id)
        required_status = (
            "Pending"
            if session.current_step == "images"
            else "More Information Required"
        )
        return bool(
            property_record is not None
            and property_record.submitter_id == user.user_id
            and property_record.status == required_status
        )

    def handle_document(self, user_id: str, document_type: str, data: bytes, mime_type: str) -> str:
        user = self._get_submitter(user_id)
        session = self._active_session(user.user_id)
        if session is None or session.current_step not in {"images", "documents", "resubmission_documents"}:
            return "Start a property submission before sending ownership documents."
        try:
            values = json.loads(session.collected_data or "{}")
            property_id = values.get("property_id")
            if not property_id:
                return "Property reference missing. Please restart your submission."
            property_record = self.db.get(Property, property_id)
            required_status = (
                "More Information Required"
                if session.current_step == "resubmission_documents"
                else "Pending"
            )
            if (
                property_record is None
                or property_record.submitter_id != user.user_id
                or property_record.status != required_status
            ):
                return "This property upload is no longer active."
            save_property_document(self.db, property_id, document_type, data, mime_type)
        except ValueError as exc:
            return str(exc)
        return f"{document_type} received and linked to the property. Send another file or reply Done."

    def start_resubmission(self, user_id: str, property_code: str) -> str:
        """Open a More Information Required listing for its owner to update."""
        user = self._get_submitter(user_id)
        property_record = self.db.scalar(
            select(Property).where(
                Property.property_code == property_code.upper(),
                Property.submitter_id == user.user_id,
                Property.status == "More Information Required",
            )
        )
        if property_record is None:
            return "I couldn't find a property requiring more information under this account. Check the reference and try again."

        session = self._active_session(user.user_id)
        if session is not None:
            try:
                existing_data = json.loads(session.collected_data or "{}")
            except (TypeError, json.JSONDecodeError):
                existing_data = {}
            if existing_data.get("property_id") != property_record.property_id:
                return "Finish or cancel your current property conversation before starting this resubmission."
            if session.current_step not in {"resubmission_details", "resubmission_documents"}:
                return "Finish or cancel your current property conversation before starting this resubmission."
            return self._resubmission_prompt(property_record, existing_data)

        latest_review = self.db.scalar(
            select(PropertyReview)
            .where(
                PropertyReview.property_id == property_record.property_id,
                PropertyReview.decision == "More Information Required",
            )
            .order_by(PropertyReview.reviewed_at.desc(), PropertyReview.review_id.desc())
            .limit(1)
        )
        data = {
            "property_id": property_record.property_id,
            "property_code": property_record.property_code,
            "resubmission_response": None,
            "administrator_request": latest_review.review_comment if latest_review else None,
        }
        session = ConversationSession(
            user_id=user.user_id,
            process_type=PROCESS_TYPE,
            current_step="resubmission_details",
            collected_data=json.dumps(data, ensure_ascii=False),
        )
        self.db.add(session)
        self.db.commit()
        return self._resubmission_prompt(property_record, data)

    @staticmethod
    def _resubmission_prompt(property_record: Property, data: dict) -> str:
        request = data.get("administrator_request")
        message = (
            f"Property {property_record.property_code} needs more information. "
            "Reply with the requested details."
        )
        if request:
            message += f"\nAdministrator's request: {request}"
        message += "\nAfter your response, you can attach updated photos or a supporting document and reply Done."
        return message

    def _complete_resubmission(
        self,
        user: User,
        session: ConversationSession,
        data: dict,
    ) -> str:
        property_id = data.get("property_id")
        response = (data.get("resubmission_response") or "").strip()
        property_record = self.db.get(Property, property_id) if property_id else None
        if (
            property_record is None
            or property_record.submitter_id != user.user_id
            or property_record.status != "More Information Required"
        ):
            return "This property can no longer be resubmitted from this conversation. Please contact RentalVerify."
        if not response:
            return "Please send the requested additional details before replying Done."

        timestamp = datetime.now(timezone.utc).isoformat(timespec="minutes")
        prior_description = (property_record.description or "").rstrip()
        property_record.description = (
            f"{prior_description}\n\n" if prior_description else ""
        ) + f"Submitter response ({timestamp}):\n{response}"
        property_record.status = "Pending"
        property_record.availability_status = "Unavailable"
        session.current_step = "completed"
        session.collected_data = json.dumps(data, ensure_ascii=False)
        verify_property(self.db, property_record.property_id)
        return (
            f"Thank you. Property {property_record.property_code} has been resubmitted "
            "for administrator review. Its status is Pending."
        )

    def _get_submitter(self, user_id: str) -> User:
        user = self.db.get(User, user_id)

        if (
            user is None
            or user.user_role not in VALID_ROLES
            or (user.account_status or "Pending").casefold() != "approved"
        ):
            raise ValueError(
                "An approved Landlord or Agent account "
                "is required to submit a property."
            )

        return user

    def _active_session(
        self, user_id: str
    ) -> ConversationSession | None:
        return self.db.scalar(
            select(ConversationSession)
            .where(
                ConversationSession.user_id == user_id,
                ConversationSession.process_type == PROCESS_TYPE,
                ConversationSession.current_step.not_in(
                    TERMINAL_STEPS
                ),
            )
            .order_by(
                ConversationSession.updated_at.desc(),
                ConversationSession.session_id.desc(),
            )
            .limit(1)
        )

    @staticmethod
    def _normalize_role(value: str) -> str | None:
        folded = re.sub(r"[^a-z ]+", " ", value.casefold()).strip()
        folded = re.sub(r"^(?:(?:as\s+)?(?:i\s+am\s+)?(?:a|an)\s+)", "", folded).strip()
        return next((role for role in VALID_ROLES if role.casefold() == folded), None)

    @staticmethod
    def _bounded_integer(
        value: str, *, minimum: int, maximum: int
    ) -> int | None:
        if not re.fullmatch(r"\d+", value.strip()):
            return None

        number = int(value)

        return (
            number
            if minimum <= number <= maximum
            else None
        )

    @staticmethod
    def _rent_amount(value: str) -> Decimal | None:
        return parse_naira_amount(value)

    def _next_property_code(self) -> str:
        existing = self.db.scalars(
            select(Property.property_code).where(
                Property.property_code.like("PROP-%")
            )
        ).all()

        numbers = [
            int(match.group(1))
            for code in existing
            if (
                match := re.fullmatch(r"PROP-(\d+)", code)
            ) is not None
        ]

        return f"PROP-{max(numbers, default=0) + 1:04d}"

    @staticmethod
    def _prompt(step: str) -> str:
        prompts = {
            "role": "Are you submitting as a Landlord or an Agent?",
            "address": "What is the property's street address?",
            "location": "Which neighbourhood or area is the property in?",
            "property_type": (
                "What type of property is it "
                "(for example, Flat or Self-contained)?"
            ),
            "bedrooms": "How many bedrooms does it have?",
            "bathrooms": "How many bathrooms does it have?",
            "rent_amount": (
                "What is the yearly rental amount in naira? "
                "(e.g. ₦1,200,000)"
            ),
            "description": "Please describe the property.",
            "confirmation": (
                "Reply Yes to submit this property, or No to cancel."
            ),
            "images": (
                "Send your property photos one at a time. "
                "Reply Done when you have finished."
            ),
            "documents": "Send at least one ownership or authorisation document, then reply Done.",
            "resubmission_details": "Reply with the additional details requested by the administrator.",
            "resubmission_documents": "Send updated photos or a supporting document, then reply Done.",
        }

        return prompts.get(
            step,
            "Send a new message to start a property submission.",
        )

    @staticmethod
    def _summary(data: dict) -> str:
        return (
            "Please check your property details:\n"
            f"Submitter type: {data.get('submitter_role', '—')}\n"
            f"Address: {data.get('address', '—')}\n"
            f"Location: {data.get('location', '—')}\n"
            f"Property type: {data.get('property_type', '—')}\n"
            f"Bedrooms: {data.get('bedrooms', '—')}\n"
            f"Bathrooms: {data.get('bathrooms', '—')}\n"
            f"Yearly rent: ₦{data.get('rent_amount', '—')}\n"
            f"Description: {data.get('description', '—')}\n\n"
            "Reply Yes to submit this property, or No to cancel."
        )

