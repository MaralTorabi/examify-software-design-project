from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from api.auth import CurrentUser
from api.storage import unit_of_work
from core.errors import ValidationError
from core.schemas import (
    AnswerReceipt,
    AnswerSubmission,
    ExamCreateRequest,
    ExamSessionOut,
    StudentQuestionView,
)
from domain.application.exam_service import ExamApplicationService

router = APIRouter(prefix="/api/v1/exams", tags=["exams"])


class SubmitAnswer(BaseModel):
    submission_id: UUID
    question_id: UUID
    selected_index: Annotated[int, Field(strict=True, ge=0)]
    session_id: UUID | None = None
    schema_version: str = "1.0"


def exam_service(request: Request, *, write: bool = False) -> ExamApplicationService:
    return ExamApplicationService(unit_of_work(request, write=write), reveal_practice_answers=False)


@router.post("", status_code=201)
def create(body: ExamCreateRequest, request: Request, user: CurrentUser) -> ExamSessionOut:
    if body.target_question_count > 30:
        raise ValidationError("The prototype supports up to 30 questions per exam.")
    return exam_service(request, write=True).create_session(user.id, body)


@router.post("/{session_id}/start")
def start(session_id: UUID, request: Request, user: CurrentUser) -> ExamSessionOut:
    return exam_service(request, write=True).start(user.id, session_id)


@router.get("/{session_id}/next-question")
def next_question(
    session_id: UUID, request: Request, response: Response, user: CurrentUser
) -> StudentQuestionView | None:
    response.headers["Cache-Control"] = "no-store"
    return exam_service(request, write=True).next_question(user.id, session_id)


@router.post("/{session_id}/submit-answer", response_model_exclude_none=True)
def submit_answer(
    session_id: UUID, body: SubmitAnswer, request: Request, user: CurrentUser
) -> AnswerReceipt:
    if body.session_id is not None and body.session_id != session_id:
        raise ValidationError("The session ID does not match the URL.")
    if body.schema_version != "1.0":
        raise ValidationError("Unsupported answer schema version.")
    answer = AnswerSubmission(
        submission_id=body.submission_id,
        session_id=session_id,
        question_id=body.question_id,
        selected_index=body.selected_index,
    )
    return exam_service(request, write=True).submit_answer(user.id, answer)


@router.post("/{session_id}/complete")
def complete(session_id: UUID, request: Request, user: CurrentUser) -> ExamSessionOut:
    return exam_service(request, write=True).complete(user.id, session_id)


@router.post("/{session_id}/grade")
def grade(session_id: UUID, request: Request, user: CurrentUser):
    return exam_service(request, write=True).grade_result(user.id, session_id)


@router.get("/{session_id}/report")
def report(session_id: UUID, request: Request, user: CurrentUser):
    return exam_service(request).report(user.id, session_id)
