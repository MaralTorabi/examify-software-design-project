"""Exam center catalog and local assistant endpoints."""

from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from api.auth import CurrentUser
from api.routes.exams import owned_exam
from core.errors import AuthorizationError
from core.types import ExamStateEnum
from services.integration.locations import Location, LocationBatch, LocationInput, add_location
from services.integration.locations import list_locations as query_locations

router = APIRouter(prefix="/api/v1", tags=["integration"])
editor_header = APIKeyHeader(name="X-Location-Editor-Token", auto_error=False)
STATUS_PATH = "/exams/{session_id}/status"


class ExamStatus(BaseModel):
    session_id: UUID
    state: ExamStateEnum
    answered_count: int
    target_question_count: int


@router.get("/locations")
def list_locations(
    request: Request,
    response: Response,
    q: Annotated[str, Query(max_length=120)] = "",
    batch: Annotated[list[LocationBatch] | None, Query()] = None,
) -> list[Location]:
    response.headers["Cache-Control"] = "no-store"
    with request.app.state.store.transaction() as connection:
        return query_locations(connection, batch or list(LocationBatch), q)


@router.post("/locations/{batch}", status_code=201)
def create_location(
    batch: LocationBatch,
    point: LocationInput,
    request: Request,
    token: Annotated[str | None, Depends(editor_header)],
) -> Location:
    expected = request.app.state.settings.location_editor_token
    if not expected or not token or not compare_digest(token.encode(), expected.encode()):
        raise AuthorizationError("A valid location editor token is required.")
    with request.app.state.store.transaction(write=True) as connection:
        return add_location(connection, batch, point)


@router.get(STATUS_PATH)
def exam_status(
    session_id: UUID, request: Request, response: Response, user: CurrentUser
) -> ExamStatus:
    response.headers["Cache-Control"] = "no-store"
    with request.app.state.store.transaction() as connection:
        exam = owned_exam(connection, session_id, user)
    return ExamStatus(
        session_id=session_id,
        state=exam["state"],
        answered_count=len(exam["answers"]),
        target_question_count=exam["target_question_count"],
    )


@router.get("/assistant/config")
def assistant_config():
    return {
        "name": "check_exam_status",
        "description": "وضعیت و تعداد پاسخ‌های آزمون جاری را برگردان.",
        "method": "GET",
        "url": router.prefix + STATUS_PATH,
        "parameters": {
            "session_id": {"type": "string", "format": "uuid", "in": "path", "required": True}
        },
        "auth": {"type": "header", "name": "Authorization", "value": "Bearer {access_token}"},
        "faq": [
            {
                "question": "چطور آزمون را شروع کنم؟",
                "answer": "منبع را انتخاب کنید و پس از تأیید سؤال‌ها، «شروع آزمون» را بزنید.",
            },
            {
                "question": "مراکز آزمون را کجا ببینم؟",
                "answer": "از پیوند «نقشهٔ مراکز آزمون» استفاده کنید و نام مرکز را جست‌وجو کنید.",
            },
        ],
    }
