# MenoMate Core Backend

The central API and domain engine for **MenoMate** — an intelligent, privacy-first women's health and wellness platform. Built with **FastAPI**, **SQLAlchemy**, and **Supabase (PostgreSQL + Auth)**, this service manages cycle predictions, daily health logs, health history, deterministic therapy policy, and AI-assisted care workflows.

---

## 1. System Overview

MenoMate Core acts as the single authoritative backend and database access layer for the MenoMate platform. The mobile app uses Supabase Auth for sign-in and sends its access token to authenticated FastAPI endpoints. [MenoMate Mobile](https://github.com/MenoMate/menomate-mobile)

### Key Capabilities
- **Authoritative Cycle Prediction**: Robust Weighted Moving Average (`robust_wma_v1`) with MAD outlier trimming, variability tracking, and strict observational training.
- **Offline-First Synchronization Target**: Idempotent REST endpoints with natural keys `(user_id, log_date)` supporting seamless multi-device and offline sync.
- **Therapy policy and history** — Core calculates bounded recommendations and stores sessions explicitly saved by signed-in users. The app talks directly to the wearable over BLE.
- **Contextual Care & Triage**: Intelligent assistant orchestration integrating symptom context, red-flag emergency triage, and Groq LLM inference with deterministic fallback.
- **Reproductive modules** — Fertility, pregnancy, and reproductive-aging modules are implemented in Core/mobile but outside active demo navigation (parked for future development).
- **Strict Timezone Semantics**: User-local calendar dates (`DATE`) cleanly separated from UTC timestamps (`TIMESTAMPTZ`).

---

## Account data controls

`GET /api/v1/account/export` returns user-owned application records as JSON. `DELETE /api/v1/account` hard-deletes the authenticated Supabase Auth user. Configure `SUPABASE_SERVICE_ROLE_KEY` only on Core to enable deletion. The production `profiles.user_id` foreign key to `auth.users(id)` must use `ON DELETE CASCADE` so removal deletes the user's application records in the same operation. Confirm this on the target database and use a synthetic account for the first live check. No live configuration is changed by this patch.

## 2. Architecture & Boundaries

```text
       Flutter Mobile Client (menomate-mobile)
                         |
           HTTPS + Supabase JWT Bearer
                         v
       FastAPI Application (MenoMate Core)
   ┌──────────────────────┬────────────────────────┐
   │ Authentication       │ Cycle & Health Engine  │
   │ (Supabase JWT)       │ (Predictions & Ledger) │
   ├──────────────────────┼────────────────────────┤
   │ Care Orchestration   │ Therapy Safety Policy  │
   │ (Triage + Groq LLM)  │ (Deterministic Bounds) │
   └──────────────────────┴────────────────────────┘
                         |
               Async PostgreSQL Engine
                         v
             Supabase PostgreSQL Store
```

### Architectural Boundaries
1. **Care and therapy policy** — The assistant provides guidance and a separate deterministic service computes therapy recommendations. Device commands originate from user controls in the mobile app. The firmware enforces its own limits.
2. **Cycle forecasts** — Core computes predictions and phase values. Mobile caches them and derives observed statistics from local records.
3. **Database access** — FastAPI mediates app access to PostgreSQL. User-owned routes use the authenticated user ID.

---

## 3. Core Engine Specifications

### A. Cycle Prediction Engine (`robust_wma_v1`)
- **Algorithm**: Recency-weighted moving average over completed, observed cycles (`period_start <= user-local today`).
- **Outlier Mitigation**: Median Absolute Deviation (MAD) filtering trims anomalous cycles before weighting.
- **Bounds**: Predictions are constrained between 20 and 45 days.
- **Zero-History Behavior**: Falls back to user-declared `usual_cycle_days` with low confidence. If unprovided, cleanly reports `insufficient_data` instead of inventing arbitrary 28-day assumptions.
- **Prediction ledger** — Eligible forecasts are recorded in `prediction_ledger` and evaluated against later observed period starts.

### B. Therapy Policy & Physical Safety
- **Recommendation cap** — Core bounds recommendations with `MAX_POLICY_TEMP_CELSIUS = 44.0 °C`. The current DRV8833 firmware accepts targets through **42 °C** and trips at a **43 °C** NTC reading in normal heat mode.
- **Deterministic scaling** — The logged pain score selects a recommendation band. The thermal sensitivity setting adjusts the suggested temperature within that band.
- **Session evidence** — Saved session settings, duration and optional feedback can inform Care when the relevant consent is granted and the server supports that path.

### C. Contextual Care & Triage Engine
- **Red-flag handling** — Care checks incoming messages for configured urgent symptom patterns before provider generation.
- **Semantic actions** — Replies can include structured client actions such as `open_logger` and `seek_emergency_care`.
- **LLM integration** — Care uses Groq when configured and falls back to deterministic replies if the provider is unavailable or its output fails validation.
- **Consent** — Provider requests may include the current message and earlier user-authored messages from the active chat. Saved-record data sent to Groq is limited to the relevant categories allowed by stored consent, narrowed by the current request.

### D. Timezone & Calendar Discipline
- **Calendar Dates (`DATE`)**: `period_start`, `period_end`, `log_date`, `observation_date`, `estimated_due_date` store the user's wall-clock calendar date without UTC shifting.
- **Instants (`TIMESTAMPTZ`)**: `created_at`, `updated_at`, session start/end are strictly stored in UTC.
- **User-Local "Today"**: The server evaluates "today" using the user's stored IANA timezone (e.g., `Asia/Kolkata`, `America/New_York`).

---

## 4. API Surface

Application routes are mounted under `/api/v1`. Interactive OpenAPI documentation is accessible at `/docs` (Swagger UI) and `/redoc`.

| Domain | Base Path | Core Responsibilities |
| :--- | :--- | :--- |
| **Auth** | `/api/v1/auth` | User identity validation and token inspection (`/me`) |
| **Account** | `/api/v1/account` | User data export (`GET /export`) and account deletion (`DELETE /`) |
| **Profile** | `/api/v1/profile` | Preferences, units, theme, IANA timezone, birth year/month |
| **Onboarding** | `/api/v1/onboarding` | Atomic registration of initial profile and cycle baseline |
| **Cycles** | `/api/v1/cycles` | Period start/end dates, retrospective closures, current cycle state |
| **Daily Logs** | `/api/v1/logs` | Daily wellness entries and date-range retrieval for synced logs |
| **Symptoms** | `/api/v1/symptoms` | Public canonical symptom catalog |
| **Summary** | `/api/v1/summary` | Aggregated cycle metrics, length variability, symptom trends |
| **Health Context** | `/api/v1/health-context` | Clinical background, medical conditions, current medications |
| **Reproductive** | `/api/v1/reproductive` | Retained fertility, pregnancy, and reproductive-aging endpoints |
| **Devices** | `/api/v1/devices` | ESP32 wearable BLE registration and pairing state |
| **Therapy** | `/api/v1/therapy` | Deterministic recommendations and explicit session save and history under `/sessions` |
| **Care** | `/api/v1/care` | Chat, insights, saved preferences, and personalization consent |
| **System** | `/`, `/health` | Public service information and liveness check |

---

## 5. Database & Data Architecture

- **Engine**: PostgreSQL via async SQLAlchemy and `asyncpg`.
- For a fresh database, run the baseline schema, then apply Care migrations 0010 and 0011 in order. (`0012` is only for existing databases created before `daily_logs.daily_impact` was added to the baseline.) [Baseline schema](supabase_initial_schema.sql) · [0010 Care personalization](migrations/0010_care_personalization_v1.sql) · [0011 Care consent](migrations/0011_care_consent_v1.sql)
- For an existing database, apply only missing migrations in filename order. [Migrations](migrations/)

### Core Tables
1. `profiles`: User preferences, stored IANA timezone, birth year/month.
2. `cycles`: Start and end dates with `UNIQUE(user_id, period_start)` constraints.
3. `daily_logs` & `symptom_logs`: Daily tracking indexed by `(user_id, log_date)`.
4. `prediction_ledger`: Historical tracking of predicted vs. observed cycle parameters.
5. `health_contexts`, `health_conditions`, `medications`: User-declared health background.
6. `fertility_observations`: Quantitative logs (LH tests, BBT temperatures, cervical mucus).
7. `pregnancy_contexts`: Singleton pregnancy tracking mode with provenance-based dating.
8. `reproductive_aging_contexts`: User-recorded perimenopause/menopause notes.
9. `devices` & `therapy_sessions`: BLE hardware records and telemetry logs.
10. `care_memories` & `care_consents` store explicit saved preferences and selected sharing categories.

---

## 6. Local Development

### Prerequisites
- Python 3.11+ (developed and verified on Python 3.12)
- A Supabase Auth project and PostgreSQL database. PostgreSQL can run locally for development.
- PowerShell, Bash, or terminal of choice

### Setup Instructions
```bash
# 1. Clone the repository
git clone https://github.com/MenoMate/MenoMate_core.git
cd MenoMate_core

# 2. Create and activate virtual environment
python -m venv .venv
# Windows:
.\.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Set the values described in Environment Variables below
```

Initialize PostgreSQL using the schema and migration instructions above. Keep `.env`, database credentials, JWT signing secrets, and provider keys out of version control.

### Running the Server
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```
Once running, navigate to:
- Interactive API Docs: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- Health Check: [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)

---

## 7. Testing & Quality Assurance

MenoMate Core maintains comprehensive test coverage using `pytest` and an isolated in-memory SQLite test database.

```bash
# Run the complete test suite
pytest -v

# Run focused domain tests
pytest tests/test_auth.py tests/test_cycle_calculator.py tests/test_therapy_and_devices.py
```

The test suite validates:
- JWT security matrix (ES256, RS256, HS256, audience, issuer, expiration, algorithm spoofing).
- Cycle prediction accuracy, MAD outlier resistance, and boundary clamps.
- Deterministic therapy equations and safety temperature ceilings.
- Multi-turn Care triage, red-flag escalation, and mock provider fallbacks.
- Idempotent onboarding and atomic period transaction rollbacks.

---

## 8. Deployment

The repository includes Render configuration. [Render service definition](render.yaml)

- **Start Command**:
  ```bash
  uvicorn app.main:app --host 0.0.0.0 --port $PORT
  ```
- **Health Check Path**: `/health`

### Environment Variables

| Variable | Required | Description |
| :--- | :---: | :--- |
| `DATABASE_URL` | **Yes** | PostgreSQL connection URI (`postgresql+asyncpg://...`) |
| `SUPABASE_URL` | **Yes** | Supabase project URL for JWKS discovery and token issuer checks |
| `SUPABASE_JWT_SECRET` | *Optional* | Secret string required only when legacy symmetric `HS256` signing is used |
| `SUPABASE_JWKS_URL` | *Optional* | Custom override for the JWKS endpoint (defaults to `{SUPABASE_URL}/auth/v1/.well-known/jwks.json`) |
| `SUPABASE_SERVICE_ROLE_KEY` | *Optional* | Server-only key required for `DELETE /api/v1/account` (returns `503` when unset). Never expose to mobile clients. |
| `ALLOWED_ORIGINS` | *Optional* | CORS allowed origins (default `*` in development, set to specific domains in production) |
| `AUTO_CREATE_TABLES` | *Optional* | Set to `false` in production (migrations handle schema updates) |
| `GROQ_API_KEY` | *Optional* | Server-only Groq key. Care uses deterministic replies when the key is unset. |
| `GROQ_MODEL` | *Optional* | Model identifier (defaults to `openai/gpt-oss-120b`) |

---

## 9. License

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details. Third-party algorithm acknowledgments are detailed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
