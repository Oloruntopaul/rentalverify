# Changelog

## Unreleased

- Kept availability, verification, data review, and record classification independent. Only Approved, Available, Ready for Listing, Genuine properties can appear in renter-facing results; the administrator views show all visibility blockers.
- Refined the Data Review queue into a compact, responsive review ledger and labelled sample properties as demonstrations.
- Changed the first WhatsApp welcome to role choices only, with eligible areas shown after Renter selection; natural-language search continues to collect missing preferences.
- Added administrator-permitted reapplication for rejected applicants and audited reactivation for approved inactive accounts. Lifecycle actions are recorded in an additive table; the live database has not been migrated.
- Added and updated isolated tests for property eligibility, account lifecycle, WhatsApp onboarding, and search preferences.

- Added webhook tests that create a separate temporary SQLite database and use synthetic Twilio test credentials. The app does not contact Twilio as part of these tests.
- Added duplicate webhook protection using a separate SQLite sidecar ledger keyed by Twilio `MessageSid`. SQLite's unique key and `BEGIN IMMEDIATE` allow only one simultaneous request to claim a SID; retries receive a safe TwiML acknowledgement without advancing the conversation or creating another property. The existing eight application tables are unchanged.

- Added a local text-only property submission conversation engine in `app/services/whatsapp_conversation.py`. It saves progress in the existing `conversation_sessions` table and creates properties through the existing `Property` model as `Pending` and `Unavailable`.
- The local engine expects an existing Landlord or Agent account, asks the submitter to confirm that account type, and does not create temporary users or alter account roles. Twilio connectivity and media uploads are not included.
- The existing property model requires an address and rent period, so the conversation asks for the address and records yearly rent with `rent_period = "Yearly"`. There is no bathrooms column in the approved schema; bathroom count is retained as a labelled line in the existing description field rather than adding a column.
- The rent question, validation message, confirmation summary, and tests use yearly rental amounts in naira, matching the supported `rent_period` field. The schema already represents this value; no database change is needed.
- Added temporary-SQLite tests for both submitter roles, validation, conversation resume, cancellation, Pending property creation, and the existing administrator review route.

## Unreleased

- Approved the addition of `profile_picture_path`,
  `whatsapp_notifications_consent`, and `whatsapp_consent_at` to the existing
  `users` table. A standalone, repeatable SQLite migration is provided; it is
  not run automatically at application startup. Consent timestamps record the
  most recent grant and remain unchanged if consent is later withdrawn.
- Standardised the application on OpenWA as its sole WhatsApp integration. The legacy Twilio webhook and Twilio-specific tests have been removed.
