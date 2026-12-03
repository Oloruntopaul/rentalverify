# RentalVerify

**AI-Based Rental Property Verification and Management System using WhatsApp**

RentalVerify is a final-year Computer Science project prototype. Landlords and agents submit property details and supporting files through WhatsApp. Tenants describe the kind of accommodation they need through WhatsApp. An administrator uses the web dashboard to review submitted properties and manage their availability.

## Main features

- WhatsApp communication through **OpenWA**.
- Administrator login and a protected web dashboard.
- Property submission, review and status management.
- Tenant property search using natural-language requests.
- Supporting-document text extraction (OCR assistance).
- Similar-image detection to flag possible duplicate property photographs.
- Property-image delivery through WhatsApp.

## Technology

- Python 3.11+
- FastAPI and Uvicorn
- SQLAlchemy and SQLite
- Jinja2 templates, HTML and CSS
- OpenWA for WhatsApp messaging
- Pillow and ImageHash for image processing
- Gemini API configuration for AI-assisted tasks

## Important system boundaries

- Only an administrator can approve, reject or request more information about a property.
- OCR output is supporting information. It does not prove that a document is genuine or that a person owns a property.
- A possible duplicate is a warning for administrator review, not an automatic rejection.
- Verification status and data-review status are separate. Approval does not by itself confirm that listing details are complete.
- A renter can see a property only when verification is `Approved`, availability is `Available`, data review is `Ready for Listing`, and record classification is `Genuine`.
- New and migrated properties start as `Needs Data Review`. Demonstration and unconfirmed records are never shown to renters.
- The system does not perform legal title verification, physical inspections, rent payments or tenancy agreements.
- Demonstration listings are marked `DEMONSTRATION — NOT A REAL PROPERTY` in the administrator dashboard. They must not be represented as verified properties available for rent.

## Property data review

The administrator's **Data Review** queue tracks listing readiness separately from verification and availability:

- `Needs Data Review` means the property is hidden from renter searches until an administrator checks its source information.
- `Ready for Listing` is an explicit administrator decision. It is allowed only for a property classified as `Genuine`.
- `Unconfirmed` means the record has not been confirmed as genuine or as demonstration data.
- `Genuine` means an administrator confirmed the listing classification. It does not automatically make the property ready to list.
- `Demonstration` marks fictional or sample records. The dashboard labels them clearly and renter-facing searches exclude them.

Each administrator change to data-review status or record classification requires a reason and creates a separate history entry with the administrator and UTC change time. Verification reviews and checks remain in their existing tables. The SQLite migration adds the property columns and review history without rebuilding the properties table; it is repeatable and preserves existing IDs and relationships. Existing `PROP-0001` through `PROP-0006` are classified as demonstration data, while `PROP-0007` through `PROP-0015` remain unconfirmed. All existing properties start as `Needs Data Review`.

Renter-facing search, area counts, image delivery, interests, and contact introductions use the same backend eligibility rule. Gemini only interprets renter preferences; it cannot approve or expose a property. A flexible budget has no maximum cap. A missing budget remains unspecified and prompts a follow-up.

## WhatsApp welcome and account lifecycle

The first WhatsApp response presents the Renter, Landlord, and Agent choices without showing inventory. Eligible area counts appear only after the user chooses Renter. The conversational search flow keeps location and preferences in the existing registration-session record and asks for only the missing search details.

An administrator can permit a rejected Landlord or Agent to reapply. The applicant uses the same account identity; the new submission returns to Pending review, while prior account-review records, rejection reasons, profile snapshots, and linked documents remain attached. A separate reactivation action is available only for an approved inactive account. Both actions require an active administrator, CSRF validation, and a reason, and are recorded in the additive `account_lifecycle_actions` table. Reactivating an administrator also requires an active administrator to perform the action. Neither action changes property verification decisions.

## Project structure

```text
rental-verify/
├── app/
│   ├── main.py                 # FastAPI application entry point
│   ├── database.py             # Database connection and setup
│   ├── models/                 # SQLAlchemy database models
│   ├── routes/                 # Dashboard and OpenWA webhook routes
│   ├── services/               # Business logic and integrations
│   ├── templates/              # Jinja2 dashboard pages
│   └── static/                 # CSS and static images
├── scripts/                    # Database migration and seed scripts
├── tests/                      # Automated tests
├── sample/property_images/     # Sample property photographs
├── uploads/                    # Runtime uploads (not committed)
├── .env.example                # Environment-variable template
├── requirements.txt
└── README.md
```

## Setup

1. Install Python 3.11 or newer.
2. Create and activate a virtual environment.
3. Install dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env` and fill in the values locally. Never commit or share `.env`.
5. Start the application:

   ```bash
   uvicorn app.main:app --reload
   ```

6. Open `http://127.0.0.1:8000` in a browser.

The application exposes a health endpoint at `/health`.

## Environment variables

| Variable                | Purpose                                                         |
| ----------------------- | --------------------------------------------------------------- |
| `ADMIN_EMAIL`           | Administrator login email                                       |
| `ADMIN_PASSWORD`        | Initial administrator password, where used by the setup scripts |
| `SECRET_KEY`            | Secret used to sign administrator session cookies               |
| `OPENWA_WEBHOOK_SECRET` | Secret used to validate incoming OpenWA webhook requests        |
| `OPENWA_BASE_URL`       | OpenWA API base URL                                             |
| `OPENWA_SESSION_ID`     | OpenWA session identifier                                       |
| `OPENWA_API_KEY`        | OpenWA API key                                                  |
| `GEMINI_API_KEY`        | Gemini API credential                                           |
| `GEMINI_MODEL`          | Configured Gemini model for request interpretation              |
| `GEMINI_OCR_MODEL`      | Configured Gemini model for document text extraction            |
| `BASE_URL`              | Public application URL used for webhook URL handling            |
| `PUBLIC_BASE_URL`       | Public URL used when sharing property images                    |
| `DATABASE_PATH`         | Optional absolute path for the SQLite database                  |

Use long, unique secrets. Do not paste credentials into source code, issue trackers or project reports.

## Running tests

Run the test suite from the project root:

```bash
python -m pytest -q
```

A test should be reported as passed only when it has actually run successfully in the target environment. External OpenWA and Gemini behaviour also requires integration testing with valid credentials and a reachable service.

## WhatsApp integration

OpenWA is the application's WhatsApp integration. Configure the OpenWA webhook to point to the application's `/openwa/webhook` endpoint. Configure the webhook secret and public application URL in `.env`.

## Data and deployment notes

- SQLite and local file uploads are suitable for a demonstration prototype. A hosted deployment must use persistent storage for the database and uploaded files.
- Do not use an ephemeral filesystem for `rental.db` or uploaded documents and images.
- Keep `.env`, database files, private supporting documents and real user uploads out of public source control.
- Before deployment, rotate credentials that have been included in a shared archive and configure fresh production secrets.
- Use clearly labelled demonstration data and appropriately licensed sample photographs.
