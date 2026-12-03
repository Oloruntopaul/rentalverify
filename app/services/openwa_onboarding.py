"""WhatsApp welcome, account application, and renter search flows."""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    AccountDocument,
    AccountRegistrationSession,
    AccountReview,
    Property,
    TenantRequest,
    User,
)
from app.services.whatsapp_navigation import (
    WELCOME_MENU,
    handle_navigation_command,
)
from app.services.renter_search import (
    SearchPreferences,
    available_property_areas,
    interpret_search,
    is_flexible_budget_request,
)
from app.services.input_parsing import parse_naira_amount, parse_bedroom_count
from app.services.phone_utils import normalize_phone_number, phone_representations
from app.services.property_image_viewing import RESULTS_MENU
from app.services.property_eligibility import renter_eligibility_criteria
from app.services.account_lifecycle import reapplication_is_permitted

MAX_SEARCH_RESULTS = 5
logger = logging.getLogger(__name__)


class WhatsAppOnboardingEngine:
    """Handle non-approved accounts and renter searches over WhatsApp."""

    def __init__(self, db: Session):
        self.db = db

    def handle_text(
        self,
        phone_number: str,
        chat_id: str,
        message: str,
        *,
        public_base_url: str = "",
    ) -> str:
        rejected_user = self._find_user(phone_number)
        if rejected_user is not None and (rejected_user.account_status or "").casefold() == "rejected":
            recovery_reply = self._prepare_rejected_reapplication(
                rejected_user, phone_number, chat_id, message
            )
            if recovery_reply is not None:
                return recovery_reply

        existing_session = self._session(phone_number)
        normalized_message = " ".join((message or "").casefold().split())
        active_menu_command = bool(
            existing_session is not None
            and existing_session.current_step != "menu"
            and normalized_message in {"hi", "hello", "start", "menu"}
        )
        if _is_greeting_only(message) and not active_menu_command:
            session = existing_session
            now = datetime.now(timezone.utc)
            if session is None:
                session = AccountRegistrationSession(
                    session_id=str(uuid.uuid4()),
                    phone_number=phone_number,
                    whatsapp_chat_id=chat_id,
                    current_step="menu",
                    collected_data="{}",
                    updated_at=now,
                )
                self.db.add(session)
            else:
                session.whatsapp_chat_id = chat_id
                session.updated_at = now
            self.db.commit()
            if session.current_step == "menu":
                return _greeting_welcome(message)
            return (
                "Good morning! I'm here to help. Whenever you're ready, "
                "reply to the question from before and we'll continue."
            )

        navigation_reply = handle_navigation_command(
            self.db,
            phone_number,
            chat_id,
            message,
        )
        if navigation_reply is not None:
            if (message or "").strip().casefold() in {"hi", "hello", "start", "menu"}:
                return WELCOME_MENU
            return navigation_reply

        session = self._session(phone_number)

        if session is None:
            session = AccountRegistrationSession(
                session_id=str(uuid.uuid4()),
                phone_number=phone_number,
                whatsapp_chat_id=chat_id,
                current_step="menu",
                collected_data="{}",
                updated_at=datetime.now(timezone.utc),
            )
            self.db.add(session)
            self.db.commit()

        session.whatsapp_chat_id = chat_id
        session.updated_at = datetime.now(timezone.utc)
        answer = (message or "").strip()

        if _is_area_discovery_request(answer):
            if session.current_step == "menu":
                return self._select_renter_and_show_areas(session)
            self.db.commit()
            return self._available_areas_message(include_menu=False)

        if session.current_step == "menu":
            current_area = next(
                (
                    area
                    for area, _count in available_property_areas(self.db)
                    if area.casefold() == answer.casefold()
                ),
                None,
            )
            if current_area:
                return self._save_and_prompt(
                    session,
                    {"location": current_area, "locations": [current_area]},
                    "renter_budget",
                    f"I’ll search {current_area}. What is your maximum budget in naira? For example, ₦800,000.",
                )
            if answer not in {"1", "2", "3"} and _looks_like_natural_search(answer):
                preferences = interpret_search(answer)
                if preferences is None:
                    preferences = _fallback_search_preferences(answer)
                if preferences is not None:
                    return self._start_natural_search(session, answer, preferences, public_base_url)
                return self._save_and_prompt(
                    session, _fallback_search_data(answer), "renter_location",
                    "I can help with that. Which area or neighbourhood are you looking in?",
                )
            if _looks_like_location(answer):
                return self._save_and_prompt(
                    session,
                    {"user_role": "Tenant", "location": answer, "locations": [answer]},
                    "renter_budget",
                    f"I’ll search {answer}. What maximum budget should I use? You can say your budget is open if you have no limit.",
                )
            response = self._handle_menu(session, answer)
            if session.current_step == "menu":
                self.db.commit()
            return response

        if not answer:
            self.db.commit()
            return "Please reply with a text answer so I can continue."

        data = self._read_data(session)
        step = session.current_step

        if step == "renter_location" and answer not in {"1", "2", "3"} and _looks_like_natural_search(answer):
            preferences = interpret_search(answer)
            if preferences is None:
                preferences = _fallback_search_preferences(answer)
            if preferences is not None:
                return self._start_natural_search(session, answer, preferences, public_base_url)
            return self._save_and_prompt(
                session, _fallback_search_data(answer), "renter_location",
                "I can help with that. Which area or neighbourhood are you looking in?",
            )

        if step.startswith("renter_natural_"):
            return self._continue_natural_search(session, answer, data, public_base_url)

        if step == "registration_name":
            if len(answer) > 120 or len(answer) < 2:
                return "Please send your full name (2 to 120 characters)."
            if self._valid_email(answer):
                return "That looks like an email address. Please enter your actual full name."

            data["full_name"] = answer
            return self._save_and_prompt(
                session,
                data,
                "registration_email",
                "What is your email address? This is optional; reply Skip to continue without one.",
            )

        if step == "registration_document":
            applicant_id = data.get("applicant_id")
            has_identity = bool(self.db.scalar(select(AccountDocument.document_id).where(
                AccountDocument.user_id == applicant_id,
                AccountDocument.document_type == "Identity Document",
            ).limit(1)))
            if answer.casefold() in {"done", "finish", "submitted"} and has_identity:
                session.current_step = "menu"
                session.collected_data = "{}"
                self.db.commit()
                return "Identity document received for administrator review. Your application remains Pending until an administrator decides.\n\n" + WELCOME_MENU
            return "Please upload your identity document as a PDF, JPEG, PNG or WebP file captioned Identity Document. If an upload failed, send it again."

        if step == "registration_email":
            if answer.casefold() in {"skip", "none", "no", "-"}:
                data["email"] = None
            elif not self._valid_email(answer):
                return "That email address does not look valid. Send an email address or reply Skip."
            else:
                data["email"] = answer

            return self._create_account(session, phone_number, data)

        if step == "renter_location":
            choices = data.get("area_choices")
            if answer.isdecimal() and isinstance(choices, list):
                choice_index = int(answer) - 1
                if not 0 <= choice_index < len(choices):
                    return "Choose a listed number or type any area name."
                selected_area = choices[choice_index]
                current_areas = {
                    area.casefold() for area, _count in available_property_areas(self.db)
                }
                if selected_area.casefold() not in current_areas:
                    return self._save_and_prompt(
                        session,
                        {"area_choices": [area for area, _count in available_property_areas(self.db)]},
                        "renter_location",
                        self._location_prompt(),
                    )
                answer = selected_area
            if len(answer) > 120:
                return "Please keep the location to 120 characters or fewer. Which area are you looking in?"
            data["location"] = answer
            data["locations"] = [answer]
            data.pop("area_choices", None)
            if data.get("natural_search"):
                return self._ask_or_complete_natural(session, data, public_base_url)
            return self._save_and_prompt(
                session,
                data,
                "renter_budget",
                "What maximum budget should I use? You can say your budget is open if you have no limit.",
            )

        if step == "renter_budget":
            if is_flexible_budget_request(answer):
                data["budget_mode"] = "flexible"
                data["maximum_budget"] = None
            else:
                budget = self._parse_budget(answer)
                if budget is None:
                    return "Please enter a positive budget in naira, or say your budget is open if you have no maximum."
                data["budget_mode"] = "maximum"
                data["maximum_budget"] = str(budget)
            return self._save_and_prompt(
                session,
                data,
                "renter_property_type",
                "What type of property do you prefer? You can reply Skip if any type is fine.",
            )

        if step == "renter_property_type":
            data["property_type"] = (
                None if answer.casefold() in {"skip", "any", "no preference"} else answer
            )
            if data["property_type"] and len(data["property_type"]) > 80:
                return "Please keep the property type to 80 characters or fewer, or reply Skip."
            return self._save_and_prompt(
                session,
                data,
                "renter_bedrooms",
                "How many bedrooms would you prefer? Reply with a whole number, or Skip for any number.",
            )

        if step == "renter_bedrooms":
            if answer.casefold() in {"skip", "any", "no preference"}:
                data["bedrooms"] = None
            else:
                bedrooms = parse_bedroom_count(answer)
                if bedrooms is None:
                    return "Please enter a whole number from 0 to 30, such as 2 bedrooms, or reply Skip."
                data["bedrooms"] = bedrooms
            return self._save_and_prompt(
                session,
                data,
                "renter_facilities",
                "Any facilities you need? Separate them with commas, or reply Skip.",
            )

        if step == "renter_facilities":
            if answer.casefold() in {"skip", "any", "none", "no preference"}:
                data["facilities"] = None
            elif len(answer) > 500:
                return "Please keep facilities to 500 characters or fewer, or reply Skip."
            else:
                facilities = [part.strip() for part in answer.split(",") if part.strip()]
                if not facilities:
                    return "List facilities separated by commas, or reply Skip."
                data["facilities"] = ", ".join(facilities)

            return self._complete_search(
                session,
                phone_number,
                data,
                public_base_url=public_base_url,
            )

        # Recover safely if a stale or unknown state is found.
        session.current_step = "menu"
        session.collected_data = "{}"
        self.db.commit()
        return "Let's start again.\n\n" + WELCOME_MENU

    def _select_renter_and_show_areas(
        self,
        session: AccountRegistrationSession,
    ) -> str:
        area_choices = [area for area, _count in available_property_areas(self.db)]
        return self._save_and_prompt(
            session,
            {"user_role": "Tenant", "area_choices": area_choices},
            "renter_location",
            self._available_areas_message(include_menu=False),
        )

    def _handle_menu(
        self,
        session: AccountRegistrationSession,
        answer: str,
    ) -> str:
        data = self._read_data(session)

        if answer == "1":
            return self._select_renter_and_show_areas(session)

        if answer in {"2", "3"}:
            data = {"user_role": "Landlord" if answer == "2" else "Agent"}
            role = data["user_role"]
            return self._save_and_prompt(
                session,
                data,
                "registration_name",
                f"Let's start your {role} application. What is your full name?",
            )

        return "Please reply 1, 2 or 3.\n\n" + WELCOME_MENU

    def _create_account(
        self,
        session: AccountRegistrationSession,
        phone_number: str,
        data: dict,
    ) -> str:
        existing_user = self._find_user(phone_number)
        reapplication = bool(
            existing_user is not None
            and (existing_user.account_status or "").casefold() == "rejected"
        )
        if reapplication and not reapplication_is_permitted(
            self.db, existing_user.user_id
        ):
            return (
                "Your previous application remains on record. An administrator must permit "
                "a new application before you can reapply. Please contact RentalVerify for assistance."
            )
        if existing_user is not None and not reapplication:
            self.db.delete(session)
            self.db.commit()
            return self._duplicate_account_reply(existing_user)

        if reapplication:
            applicant = existing_user
            previous_profile = {
                "full_name": applicant.full_name,
                "email": applicant.email,
                "user_role": applicant.user_role,
            }
            applicant.full_name = data["full_name"]
            applicant.email = data.get("email")
            applicant.user_role = data["user_role"]
            applicant.account_status = "Pending"
            applicant.phone_verified_at = datetime.now(timezone.utc)
        else:
            applicant = User(
                full_name=data["full_name"],
                phone_number=phone_number,
                email=data.get("email"),
                user_role=data["user_role"],
                password_hash=None,
                account_status="Pending",
                phone_verified_at=datetime.now(timezone.utc),
                whatsapp_notifications_consent=False,
            )
            self.db.add(applicant)

        try:
            self.db.flush()
            self.db.add(
                AccountReview(
                    user_id=applicant.user_id,
                    event_type="ApplicationSubmitted",
                    comments=(
                        "Reapplication submitted through WhatsApp. "
                        f"Previous profile: {json.dumps(previous_profile, ensure_ascii=False)}. "
                        "New profile: "
                        f"{json.dumps({'full_name': applicant.full_name, 'email': applicant.email, 'user_role': applicant.user_role}, ensure_ascii=False)}."
                        if reapplication
                        else "Submitted through WhatsApp."
                    ),
                )
            )
            session.current_step = "registration_document"
            session.collected_data = json.dumps(
                {"applicant_id": applicant.user_id, "user_role": applicant.user_role},
                ensure_ascii=False,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            existing_user = self._find_user(phone_number)
            if existing_user is None:
                raise
            session = self._session(phone_number)
            if session is not None:
                self.db.delete(session)
                self.db.commit()
            return self._duplicate_account_reply(existing_user)

        action = "new application" if reapplication else "application"
        return (
            f"Thank you, {applicant.full_name}. Your {applicant.user_role} "
            f"{action} has been received and is awaiting administrator approval. "
            "Please upload your identity document as a PDF, JPEG, PNG or WebP file "
            "captioned Identity Document, then reply Done."
        )

    def _complete_search(
        self,
        session: AccountRegistrationSession,
        phone_number: str,
        data: dict,
        *,
        public_base_url: str,
        original_message: str | None = None,
    ) -> str:
        renter = self._find_user(phone_number)
        if renter is None:
            renter = User(
                full_name="WhatsApp renter",
                phone_number=phone_number,
                user_role="Tenant",
                password_hash=None,
                account_status="Pending",
                phone_verified_at=datetime.now(timezone.utc),
                whatsapp_notifications_consent=False,
            )
            self.db.add(renter)
            self.db.flush()

        facilities = data.get("facilities")
        maximum_budget = data.get("maximum_budget")
        budget_mode = data.get("budget_mode") or ("maximum" if maximum_budget is not None else "unspecified")
        if budget_mode == "flexible":
            maximum_budget = None
        elif maximum_budget is not None:
            budget_mode = "maximum"
        if maximum_budget is None and budget_mode != "flexible":
            return self._save_and_prompt(
                session,
                data,
                "renter_natural_budget",
                "What maximum budget should I use? You can say your budget is open if you have no limit.",
            )
        request_text = original_message or f"WhatsApp property search in {data['location']}"
        if budget_mode == "flexible":
            request_text += ", flexible budget with no maximum"
        elif maximum_budget is not None:
            request_text += f" up to ₦{maximum_budget}"
        if data.get("property_type"):
            request_text += f", {data['property_type']}"
        if data.get("bedrooms") is not None:
            request_text += f", {data['bedrooms']} bedroom(s)"
        if facilities:
            request_text += f", facilities: {facilities}"

        if maximum_budget is not None:
            self.db.add(
                TenantRequest(
                    tenant_id=renter.user_id,
                    original_message=request_text,
                    location=data["location"],
                    maximum_budget=Decimal(str(maximum_budget)),
                    property_type=data.get("property_type"),
                    bedrooms=data.get("bedrooms"),
                    facilities=facilities,
                )
            )
        session.current_step = "menu"
        session.collected_data = "{}"
        session.updated_at = datetime.now(timezone.utc)
        self.db.commit()

        properties = self._matching_properties(data)
        session.collected_data = json.dumps(
            {
                "user_role": "Tenant",
                "last_search_property_ids": [item.property_id for item in properties],
                "search_preferences": {
                    "user_role": "Tenant",
                    "locations": data.get("locations") or [data.get("location")],
                    "maximum_budget": str(maximum_budget) if maximum_budget is not None else None,
                    "budget_mode": budget_mode,
                    "rent_period": data.get("rent_period"),
                    "property_type": data.get("property_type"),
                    "bedrooms": data.get("bedrooms"),
                    "facilities": data.get("facilities"),
                    "quality_preference": data.get("quality_preference"),
                },
                "image_selection_pending": False,
                "result_menu_stage": "results" if properties else None,
                "selected_property_id": properties[0].property_id if len(properties) == 1 else None,
                "current_property_index": 0 if len(properties) == 1 else None,
                "photo_offset": 0,
            },
            ensure_ascii=False,
        )
        self.db.commit()
        if not properties:
            return (
                "No approved and available properties match those preferences after our data-review checks, "
                "so I couldn't find any properties to show. Reply 1 to broaden the area or change your preferences."
            )

        lines = [f"I found {len(properties)} reviewed, verified and available match(es):"]
        for index, property_record in enumerate(properties, start=1):
            lines.extend(
                [
                    f"\n{index}. {property_record.property_code}",
                    f"Address: {property_record.address}",
                    f"Location: {property_record.location}",
                    (
                        f"Rent: ₦{Decimal(property_record.rent_amount):,.2f} "
                        f"per {property_record.rent_period}"
                    ),
                    f"Type: {property_record.property_type}",
                    f"Bedrooms: {property_record.bedrooms}",
                    f"Description: {(property_record.description or 'Not provided')[:240]}",
                ]
            )
            if property_record.facilities:
                lines.append(f"Facilities: {property_record.facilities[:240]}")
            lines.append(
                f"Interested? Reply YES {property_record.property_code} to request an introduction."
            )

            if public_base_url and property_record.images:
                links = [
                    f"{public_base_url.rstrip('/')}/property-images/{image.image_id}"
                    for image in property_record.images[:2]
                ]
                if links:
                    lines.append("Photos: " + " ".join(links))

        lines.append(RESULTS_MENU)
        return "\n".join(lines)

    def _welcome_with_available_areas(self) -> str:
        """Compatibility helper: a general welcome never exposes renter inventory."""
        return WELCOME_MENU

    def _available_areas_message(self, *, include_menu: bool) -> str:
        areas = available_property_areas(self.db)
        lines = ["Great! Welcome to RentalVerify.", ""]
        if areas:
            lines.extend(
                ["We currently have reviewed, verified properties available in these areas:"]
            )
            lines.extend(
                f"• {area} — {count} available {('property' if count == 1 else 'properties')}"
                for area, count in areas
            )
            lines.append(
                "Type an area name to start searching, or tell me another area you're interested in."
            )
        else:
            lines.append(
                "There are no approved, available and reviewed properties listed right now. "
                "You can still type any area to search."
            )
        if include_menu:
            lines.extend(["", "You can also reply:", *WELCOME_MENU.splitlines()[2:]])
        return "\n".join(lines)

    def _location_prompt(self, area_choices: list[str] | None = None) -> str:
        if not area_choices:
            return "Which area or neighbourhood are you looking in? You can type any location."
        areas = available_property_areas(self.db)
        lines = ["Which area or neighbourhood are you looking in?"]
        lines.extend(
            f"{index}. {area} ({count})"
            for index, (area, count) in enumerate(areas, start=1)
        )
        lines.append("Reply with a number above or type any area name.")
        return "\n".join(lines)

    def _matching_properties(self, data: dict) -> list[Property]:
        locations = data.get("locations") or [data["location"]]
        query = select(Property).options(selectinload(Property.images))

        def count(statement):
            return self.db.scalar(statement.with_only_columns(func.count()).order_by(None)) or 0

        total_count = count(query)
        query = query.where(*renter_eligibility_criteria())
        eligible_count = count(query)
        query = query.where(
            or_(*(func.lower(Property.location).contains(location.casefold()) for location in locations))
        )
        location_count = count(query)
        budget = data.get("maximum_budget")
        if budget is not None and data.get("budget_mode") != "flexible":
            query = query.where(Property.rent_amount <= Decimal(str(budget)))
        budget_count = count(query)

        period = data.get("rent_period")
        if period:
            aliases = {"yearly": ("yearly", "annual", "annually"), "monthly": ("monthly", "month"), "weekly": ("weekly", "week"), "daily": ("daily", "day")}
            period_values = aliases.get(period.casefold(), (period.casefold(),))
            query = query.where(or_(*(func.lower(Property.rent_period) == value for value in period_values)))
        period_count = count(query)

        if data.get("property_type"):
            type_aliases = {"flat": ("flat", "apartment"), "apartment": ("flat", "apartment"), "self-contained": ("self-contained", "self contained"), "self contain": ("self-contained", "self contained")}
            type_values = type_aliases.get(data["property_type"].casefold(), (data["property_type"].casefold(),))
            query = query.where(or_(*(func.lower(Property.property_type) == value for value in type_values)))
        type_count = count(query)
        if data.get("bedrooms") is not None:
            query = query.where(Property.bedrooms == int(data["bedrooms"]))
        bedroom_count = count(query)
        for facility in (data.get("facilities") or "").split(","):
            facility = facility.strip()
            if facility:
                query = query.where(func.lower(Property.facilities).contains(facility.casefold()))
        facility_count = count(query)
        logger.info(
            "Renter search candidate counts total=%d eligible=%d location=%d budget=%d period=%d type=%d bedrooms=%d facilities=%d",
            total_count, eligible_count, location_count, budget_count,
            period_count, type_count, bedroom_count, facility_count,
        )
        return list(self.db.scalars(query.order_by(Property.rent_amount.asc(), Property.property_code.asc()).limit(MAX_SEARCH_RESULTS)).all())

    def _start_natural_search(self, session, original_message: str, preferences: SearchPreferences, public_base_url: str) -> str:
        budget_mode = preferences.budget_mode
        if preferences.maximum_budget is not None and budget_mode != "flexible":
            budget_mode = "maximum"
        elif budget_mode not in {"maximum", "flexible", "unspecified"}:
            budget_mode = "unspecified"
        data = {
            "user_role": "Tenant",
            "locations": preferences.locations,
            "location": ", ".join(preferences.locations),
            "maximum_budget": str(preferences.maximum_budget) if preferences.maximum_budget else None,
            "budget_mode": budget_mode,
            "rent_period": preferences.rent_period,
            "property_type": preferences.property_type,
            "bedrooms": preferences.bedrooms,
            "facilities": ", ".join(preferences.facilities) or None,
            "quality_preference": preferences.quality_preference,
            "original_message": original_message[:1000],
            "clarification": preferences.clarification,
            "natural_search": True,
        }
        return self._ask_or_complete_natural(session, data, public_base_url)

    def _continue_natural_search(self, session, answer: str, data: dict, public_base_url: str) -> str:
        step = session.current_step
        if step == "renter_natural_location":
            locations = [part.strip() for part in re.split(r",|\bor\b", answer, flags=re.I) if part.strip()]
            if not locations or len(locations) > 5 or any(len(item) > 80 for item in locations):
                return "Please send one or more clear areas, for example Bodija or Akobo."
            data.update(locations=locations, location=", ".join(locations))
            data["clarification"] = None
        elif step == "renter_natural_budget":
            if is_flexible_budget_request(answer):
                data["budget_mode"] = "flexible"
                data["maximum_budget"] = None
            else:
                budget = self._parse_budget(answer)
                if budget is None:
                    return "Please enter a maximum budget in naira, or say your budget is open if you have no maximum."
                data["budget_mode"] = "maximum"
                data["maximum_budget"] = str(budget)
        elif step == "renter_natural_type":
            if len(answer) > 60 or not answer.strip():
                return "Please clarify the property type, for example flat, apartment or house."
            data["property_type"] = answer.strip()
            data["clarification"] = None
        elif step == "renter_natural_bedrooms":
            if answer.casefold() in {"skip", "any", "no preference", "doesn't matter", "doesnt matter"}:
                data["bedrooms"] = None
            else:
                bedrooms = parse_bedroom_count(answer)
                if bedrooms is None:
                    return "You can send a bedroom count, such as 2, or reply Any if you have no preference."
                data["bedrooms"] = bedrooms
        elif step == "renter_natural_period":
            periods = {"yearly": "Yearly", "annual": "Yearly", "annually": "Yearly", "monthly": "Monthly", "weekly": "Weekly", "daily": "Daily"}
            period = periods.get(answer.strip().casefold())
            if period is None:
                return "Please reply Yearly, Monthly, Weekly or Daily."
            data["rent_period"] = period
        return self._ask_or_complete_natural(session, data, public_base_url)

    def _ask_or_complete_natural(self, session, data: dict, public_base_url: str) -> str:
        if data.get("clarification") == "property_type":
            return self._save_and_prompt(session, data, "renter_natural_type", "Which property type do you mean, for example flat, apartment or house?")
        if not data.get("locations"):
            return self._save_and_prompt(session, data, "renter_natural_location", "Which area or neighbourhood do you prefer?")
        budget_mode = data.get("budget_mode")
        if data.get("maximum_budget") is not None:
            budget_mode = "maximum"
        elif budget_mode not in {"flexible", "unspecified"}:
            budget_mode = "unspecified"
        data["budget_mode"] = budget_mode
        if budget_mode == "unspecified":
            location = ", ".join(data["locations"])
            prompt = (
                f"I can search around {location}. What maximum budget should I use? "
                "If you have no limit, you can say your budget is open."
            )
            return self._save_and_prompt(session, data, "renter_natural_budget", prompt)
        data["location"] = ", ".join(data["locations"])
        if budget_mode == "flexible" and data.get("bedrooms") is None and not data.get("bedrooms_prompted"):
            data["bedrooms_prompted"] = True
            return self._save_and_prompt(
                session,
                data,
                "renter_natural_bedrooms",
                self._flexible_budget_bedroom_prompt(data),
            )
        return self._complete_search(session, session.phone_number, data, public_base_url=public_base_url, original_message=data.get("original_message"))

    @staticmethod
    def _flexible_budget_bedroom_prompt(data: dict) -> str:
        locations = data.get("locations") or []
        location = ", ".join(locations)
        property_type = (data.get("property_type") or "").strip()
        if property_type:
            article = "an" if property_type[:1].casefold() in "aeiou" else "a"
            kind = f"{article} {property_type}"
            plural_kind = property_type if property_type.casefold().endswith("s") else property_type + "s"
        else:
            kind = "a property"
            plural_kind = "properties"
        if location:
            opening = f"I'd be happy to help you find {kind} in {location}. "
        else:
            opening = "I'd be happy to help with your search. "
        if re.match(r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening))\b", data.get("original_message", ""), re.I):
            opening = "Hello! Welcome to RentalVerify. " + opening
        else:
            opening = "Got it. " + opening
        if data.get("budget_mode") == "flexible":
            opening += (
                f"Since your budget is flexible, I'll consider available {plural_kind} "
                "across different price ranges. "
            )
        quality = data.get("quality_preference")
        if quality:
            opening += f"I'll note that you prefer {quality}. "
        return opening + "Do you have a preferred number of bedrooms? You can reply Any if you have no preference."

    def _save_and_prompt(
        self,
        session: AccountRegistrationSession,
        data: dict,
        step: str,
        prompt: str,
    ) -> str:
        session.current_step = step
        session.collected_data = json.dumps(data, ensure_ascii=False)
        session.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        return prompt

    def _session(
        self,
        phone_number: str,
    ) -> AccountRegistrationSession | None:
        return self.db.scalar(
            select(AccountRegistrationSession).where(
                AccountRegistrationSession.phone_number == phone_number
            )
        )

    @staticmethod
    def _read_data(session: AccountRegistrationSession) -> dict:
        try:
            data = json.loads(session.collected_data or "{}")
            return data if isinstance(data, dict) else {}
        except (TypeError, json.JSONDecodeError):
            return {}

    def _find_user(self, phone_number: str) -> User | None:
        normalized = normalize_phone_number(phone_number)
        if normalized is None:
            return None
        matches = self.db.scalars(
            select(User).where(User.phone_number.in_(phone_representations(normalized)))
        ).all()
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _normalize_phone(value: str | None) -> str | None:
        return normalize_phone_number(value or "")

    def _prepare_rejected_reapplication(
        self,
        user: User,
        phone_number: str,
        chat_id: str,
        message: str,
    ) -> str | None:
        """Continue a permitted reapplication without replacing its active form state."""
        if not reapplication_is_permitted(self.db, user.user_id):
            return (
                "Your previous RentalVerify application was not approved and remains on record. "
                "An administrator must permit a new application before you can reapply. "
                "Please contact RentalVerify for assistance."
            )

        session = self._session(phone_number)
        data = self._read_data(session) if session is not None else {}
        active_reapplication = bool(
            session is not None
            and data.get("applicant_id") == user.user_id
            and data.get("reapplication") is True
        )
        if active_reapplication and session.current_step in {
            "registration_name",
            "registration_email",
        }:
            return None

        now = datetime.now(timezone.utc)
        if not active_reapplication:
            data = {"applicant_id": user.user_id, "reapplication": True}
        if session is None:
            session = AccountRegistrationSession(
                session_id=str(uuid.uuid4()),
                phone_number=phone_number,
                whatsapp_chat_id=chat_id,
                current_step="recovery_role",
                collected_data=json.dumps(data),
                updated_at=now,
            )
            self.db.add(session)
        elif not active_reapplication:
            session.whatsapp_chat_id = chat_id
            session.current_step = "recovery_role"
            session.collected_data = json.dumps(data)
            session.updated_at = now
        else:
            session.whatsapp_chat_id = chat_id
            session.updated_at = now

        answer = (message or "").strip().casefold()
        role = None
        if answer in {"2", "landlord"}:
            role = "Landlord"
        elif answer in {"3", "agent"}:
            role = "Agent"

        if role is not None:
            data.update(recovery=True, reapplication=True, user_role=role)
            session.current_step = "registration_name"
            session.collected_data = json.dumps(data, ensure_ascii=False)
            self.db.commit()
            return f"Let's restart your {role} application. What is your full name?"

        self.db.commit()
        return (
            "An administrator has permitted a new application on your existing RentalVerify account. "
            "Reply 2 to reapply as a Landlord or 3 to reapply as an Agent."
        )

    @staticmethod
    def _duplicate_account_reply(user: User) -> str:
        if user.user_role in {"Landlord", "Agent"}:
            if user.account_status == "Approved":
                return (
                    f"This number already has an approved {user.user_role} account. "
                    "You can send a message to start a property submission."
                )
            if user.account_status == "Rejected":
                return (
                    "This number already has a RentalVerify application that was not approved. "
                    "Please contact the administration team for guidance."
                )
            return "This number already has a RentalVerify application awaiting administrator approval."
        return "This WhatsApp number is already linked to a RentalVerify account."

    @staticmethod
    def _valid_email(value: str) -> bool:
        return len(value) <= 254 and bool(
            re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value)
        )

    @staticmethod
    def _parse_budget(value: str) -> Decimal | None:
        return parse_naira_amount(value)


def _looks_like_natural_search(message: str) -> bool:
    text = (message or "").casefold().strip()
    if not text or text in {"1", "2", "3", "menu", "cancel", "restart"}:
        return False
    if is_flexible_budget_request(text):
        return True
    signals = sum(
        bool(re.search(pattern, text))
        for pattern in (
            r"\b(?:bedroom|bed|flat|apartment|house|duplex|bungalow|studio|room|place|home|accommodation|somewhere)\b",
            r"\b(?:budget|under|below|around|maximum|max|ngn|open|flexible)\b|₦|\d{5,}",
            r"\b(?:yearly|annual|monthly|weekly|daily|parking|water|security)\b",
            r"\b(?:in|around|near|at)\s+[a-z]",
        )
    )
    search_intent = bool(
        re.search(r"\b(?:need|want|looking|find|search|rent|move|help me find)\b", text)
    )
    location_phrase = bool(re.search(r"\b(?:in|around|near|at)\s+[a-z]", text))
    search_object = bool(
        re.search(
            r"\b(?:property|place|home|house|room|flat|apartment|duplex|bungalow|studio|accommodation|somewhere|rent)\b",
            text,
        )
    )
    return signals >= 2 or (search_intent and (search_object or location_phrase)) or (search_object and location_phrase)


def _is_greeting_only(message: str) -> bool:
    normalized = re.sub(r"[^a-z\s]", " ", (message or "").casefold())
    normalized = " ".join(normalized.split())
    return normalized in {
        "hi there", "hello there", "hey there",
        "good morning", "good morning there", "morning", "good afternoon",
        "afternoon", "good evening", "evening", "greetings", "good day",
        "how are you", "how are you doing", "how far",
    }


def _greeting_welcome(message: str) -> str:
    """Answer a greeting with the role menu, without showing renter inventory."""
    normalized = " ".join((message or "").casefold().split())
    if normalized in {"hi", "hello", "hey", "hi there", "hello there", "hey there"}:
        return WELCOME_MENU
    if "morning" in normalized:
        greeting = "Good morning! 👋"
    elif "afternoon" in normalized:
        greeting = "Good afternoon! 👋"
    elif "evening" in normalized:
        greeting = "Good evening! 👋"
    else:
        greeting = "Hello! 👋"
    return f"{greeting}\n\n{WELCOME_MENU}"


def _fallback_search_preferences(message: str) -> SearchPreferences:
    """Keep explicit details when Gemini is unavailable; never guess missing values."""
    text = (message or "").strip()
    location_match = re.search(
        r"\b(?:in|around|near|at)\s+(?:the\s+)?([a-z][a-z0-9'’ -]{1,78}?)"
        r"(?=\s+(?:and|with|for|but|my|budget|maximum|under|below|up\s+to|"
        r"looking|want|need)\b|[,?.!]|$)",
        text,
        re.IGNORECASE,
    )
    locations = [location_match.group(1).strip()] if location_match else []
    type_match = re.search(
        r"\b(apartment|flat|house|duplex|bungalow|studio|self[ -]?contained|room)\b",
        text,
        re.IGNORECASE,
    )
    property_type = type_match.group(1).strip() if type_match else None
    bedroom_match = re.search(r"\b(?:\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)[ -]?(?:bed(?:room)?s?)\b", text, re.I)
    bedrooms = parse_bedroom_count(bedroom_match.group(0)) if bedroom_match else None
    budget_match = re.search(
        r"\b(?:budget|maximum|max|under|below|up\s+to|spend|not\s+more\s+than)\b"
        r"(?:\s+(?:is|of|around|about|at))?\s*(?:₦|NGN\s*)?"
        r"([\d,]+(?:\.\d+)?\s*[kKmM]?)",
        text,
        re.IGNORECASE,
    )
    maximum_budget = parse_naira_amount(budget_match.group(1)) if budget_match else None
    flexible = is_flexible_budget_request(text)
    if flexible:
        maximum_budget = None
        budget_mode = "flexible"
    else:
        budget_mode = "maximum" if maximum_budget is not None else "unspecified"
    quality_match = re.search(
        r"\b(?:somewhere|something|place)\s+(?:really\s+)?(nice|good|beautiful|comfortable|clean|safe|spacious)\b",
        text,
        re.IGNORECASE,
    )
    quality_preference = (
        quality_match.group(0).strip() if quality_match else None
    )
    return SearchPreferences(
        locations=locations,
        maximum_budget=maximum_budget,
        rent_period=None,
        property_type=property_type,
        bedrooms=bedrooms,
        facilities=[],
        clarification=None,
        budget_mode=budget_mode,
        quality_preference=quality_preference,
    )


def _fallback_search_data(message: str) -> dict:
    preferences = _fallback_search_preferences(message)
    return {
        "locations": preferences.locations,
        "location": ", ".join(preferences.locations),
        "maximum_budget": str(preferences.maximum_budget) if preferences.maximum_budget is not None else None,
        "budget_mode": preferences.budget_mode,
        "property_type": preferences.property_type,
        "bedrooms": preferences.bedrooms,
        "facilities": None,
        "quality_preference": preferences.quality_preference,
        "original_message": message[:1000],
        "natural_search": True,
    }


def _is_area_discovery_request(message: str) -> bool:
    text = (message or "").casefold()
    area_words = r"(?:areas?|locations?|neighbou?rhoods?)"
    return bool(
        re.search(
            rf"\b(?:what|which|where|show|list|available)\b.{{0,50}}\b{area_words}\b"
            rf"|\b{area_words}\b.{{0,50}}\b(?:available|have|properties|apartments|flats)\b",
            text,
        )
    )


def _looks_like_location(message: str) -> bool:
    value = (message or "").strip()
    lowered = value.casefold()
    if not 2 <= len(value) <= 120 or value in {"1", "2", "3"}:
        return False
    return not any(
        phrase in lowered
        for phrase in ("landlord", "agent", "list my property", "submit a property")
    )
