# Examify — AI-Powered PDF Ingestion & Adaptive Exam Platform

**Examify** is an enterprise-grade, adaptive testing system built with Python 3.14+ that automatically ingests educational and reference PDF documents, extracts verifiable source material, generates grounded multiple-choice questions via modern AI adapters (with deterministic offline mock fallback), and conducts dynamic, adaptive student exam sessions.

---

## 1. Architectural Foundation — Layered Modular Monolith

Examify follows a strict **Layered Modular Monolith** architecture with single-direction dependency flow:

```
┌─────────────────────────────────────────────────────────────┐
│                    API Gateway (`api/`)                     │
│  FastAPI Endpoints, Auth (JWT), Exception Envelope Filter   │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│              Application & Services (`services/`)           │
│  Ingestion (pypdf), AI Generation Subsystem, Adaptive Engine│
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                  Domain Layer (`domain/`)                   │
│  Pure Entities, State Machine, Factory, Ports, Persistence  │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                   Core Layer (`core/`)                      │
│  Frozen Shared Contracts (Pydantic V2), Types, Errors, Conf │
└─────────────────────────────────────────────────────────────┘
```

### Core Dependency Rules
1. **`core/` is isolated and frozen**: Contains standard application exceptions, enumerations, configuration (`pydantic-settings`), and immutable Pydantic V2 data transfer contracts (`FrozenContract`). It imports nothing from outer layers.
2. **`domain/` contains pure business logic**: Entities, question factories (`QuestionFactory`), exam session lifecycle state machines (`ExamStateEnum`), and port interfaces.
3. **`services/` orchestrates workflows**:
   - `services/ingestion/`: Physical page-aware PDF extraction (1-indexed).
   - `services/ai/`: Decoupled `AIAdapter` interface with 3-stage quote validation, deterministic `OfflineMockAIAdapter`, and `FallbackAIAdapter`.
   - `services/adaptive/`: Strategy-pattern driven difficulty adaptation (`ConsecutiveAnswersStrategy`, `RollingAccuracyStrategy`).
4. **`api/` exposes HTTP transport**: Translates HTTP requests into domain/service invocations, enforces security/auth, and guarantees student-facing response models strictly redact answer keys and teacher explanations.

---

## 2. Python 3.14 Setup & Development Instructions

### Prerequisites
- **Python 3.14+**
- **Git**
- Recommended package manager: **uv** or standard **pip**

### Installation

Clone the repository and navigate into the project root:
```powershell
git clone https://github.com/MaralTorabi/examify-software-design-project.git
cd examify-software-design-project
```

#### Option A: Using `uv` (Recommended)
```powershell
uv venv
.venv\Scripts\activate
uv sync
```

#### Option B: Using standard Python `pip`
```powershell
python -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -e .[dev]
```

### Running Tests
Execute the comprehensive contract, unit, and subsystem test suite:
```powershell
pytest
```

### Running Linter & Quality Gates
Enforce code formatting and contract integrity:
```powershell
ruff check .
```

---

## 3. Team Branching & RAD Strategy

The project baseline is anchored at tag `architecture-v1.0` on `main`. Team members work on decoupled feature branches:
- `feat/domain-persistence`: Domain models, database schema, State & Factory patterns.
- `feat/api-client-gateway`: FastAPI routes, auth dependency, student UI client.
- `feat/services-ai-adaptive`: AI generation pipelines, fallback adapter, adaptive strategies.
- `feat/services-ingestion`: PDF page-level parsing and validation.

All feature branches branch from and merge cleanly back into `main` against frozen `core/` contracts.

## 4. Exam centers and local assistant

From the repository root, create a separate Windows environment and launch the app.

```powershell
uv python install 3.14
$examifyEnv = Join-Path $env:TEMP 'examify-integration-py314'
uv venv --python 3.14 $examifyEnv
$examifyPython = Join-Path $examifyEnv 'Scripts/python.exe'
uv pip install --python $examifyPython -r pyproject.toml --extra dev
& $examifyPython -B -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

- Open `/` for the exam, `/docs` for Swagger, and `/map` for the public exam center map. The map refreshes every five seconds and keeps a local list when Leaflet or the tile service is unavailable. The base map uses Leaflet from unpkg and OpenStreetMap tiles.
- `GET /api/v1/locations?q=…&batch=2&batch=3` reads centers. Omit `batch` to search all groups. The app copies the five scenario points into its own SQLite catalog on startup.
- `POST /api/v1/locations/{batch}` appends one center to the selected batch. Set `LOCATION_EDITOR_TOKEN` to a private operator token before startup and send it as the `X-Location-Editor-Token` header. Writes are disabled by default.
- `GET /api/v1/assistant/config` provides the local FAQ and an HTTP connector description. The `check_exam_status` tool calls `GET /api/v1/exams/{session_id}/status` with the exam owner's bearer token. The FAQ and status widget in the exam sidebar work without an external model or paid key. The connector description is for an HTTP tool and uses a relative URL, so external clients must resolve it against the server origin.
- The question bank's optional live toggle sends `use_live`. The app shows the generation mode returned by the API. Mock generation is the default and remains available when the live provider cannot be used.

Run the integration tests, the full suite, and Ruff from the repository root.

```powershell
& $examifyPython -B -m pytest -p no:cacheprovider tests/api/test_integration_scenarios.py
& $examifyPython -B -m pytest -p no:cacheprovider
& $examifyPython -B -m ruff check --no-cache .
```

## 5. Application storage and upgrades

The HTTP API uses the 11 SQLAlchemy domain tables for accounts, document pages
and permissions, generation runs and question sources, and the exam lifecycle.
Exam endpoints and the assistant status tool share the same application service.
The map catalog continues to use its own table in the same SQLite database.

On startup, Examify upgrades existing file-based SQLite databases and imports
prototype accounts, documents, question banks, permissions, sessions, submitted
answers and reports under their existing public IDs. It leaves the original
`prototype_*` tables available for reference. Subsequent requests use the domain
tables. The upgrade runs in one transaction and can be repeated after a restart.
Set `DATABASE_URL` to a separate SQLite file to try the upgrade on a copy.
