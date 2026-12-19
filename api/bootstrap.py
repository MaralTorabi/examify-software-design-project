"""Compose the gateway using the services available on the sprint baseline."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_urlsafe

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import sessionmaker
from starlette.concurrency import run_in_threadpool

from api.exception_handlers import register_exception_handlers
from api.routes import auth, documents, exams, health, integration
from api.storage import LocationStore
from core.config import Settings, get_settings
from domain.persistence.database import build_engine
from domain.persistence.migrations import initialize_schema
from services.ai import OfflineMockAIAdapter, QuestionGenerationService
from services.ai.live_adapter import build_default_ai_adapter
from services.integration.locations import initialize_locations

DEFAULT_DEV_SECRET = "examify-development-secret-key-change-in-production"
CLIENT_PATH = Path(__file__).resolve().parent.parent / "client"


def init_db(engine: Engine, store: LocationStore) -> None:
    store.path.parent.mkdir(parents=True, exist_ok=True)
    initialize_schema(engine)
    with store.transaction(write=True) as connection:
        initialize_locations(connection)


def create_app(
    settings: Settings | None = None,
    *,
    database_path: Path | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    if database_path is None:
        url = make_url(settings.database_url)
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            raise ValueError("Examify requires a file-based SQLite database.")
        database_path = Path(url.database)
    database_path = database_path.resolve()
    store = LocationStore(database_path)
    engine = build_engine(URL.create("sqlite", database=str(database_path)))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await run_in_threadpool(init_db, engine, store)
            yield
        finally:
            await run_in_threadpool(engine.dispose)

    app = FastAPI(title="Examify", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.location_store = store
    app.state.session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app.state.jwt_secret = (
        token_urlsafe(48)
        if settings.jwt_secret in {"", DEFAULT_DEV_SECRET}
        else settings.jwt_secret
    )
    mock = OfflineMockAIAdapter()
    app.state.offline_generation = QuestionGenerationService(mock)
    app.state.live_generation = QuestionGenerationService(
        mock if settings.offline_mode else build_default_ai_adapter(settings=settings)
    )
    register_exception_handlers(app)
    origins = os.environ.get("EXAMIFY_CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            origin.strip()
            for origin in origins.split(",")
            if origin.strip() and origin.strip() != "*"
        ],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["X-Request-ID"],
    )
    for router in (health.router, auth.router, documents.router, exams.router, integration.router):
        app.include_router(router)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(CLIENT_PATH / "index.html")

    @app.get("/map", include_in_schema=False)
    def exam_centers():
        return FileResponse(CLIENT_PATH / "map.html")

    app.mount("/static", StaticFiles(directory=CLIENT_PATH), name="static")
    return app
