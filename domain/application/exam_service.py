"""The SQLAlchemy-backed adaptive exam lifecycle used by the API."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from core.errors import ConflictError, InvalidExamTransitionError, NotFoundError, ValidationError
from core.schemas import (
    AnswerReceipt,
    AnswerSubmission,
    ExamCreateRequest,
    ExamResultReport,
    ExamSessionOut,
    QuestionPayload,
    StudentQuestionView,
)
from core.types import CompletionReason, Difficulty, ExamMode, ExamStateEnum, ReviewStatus
from domain.analytics.analytics_service import AnalyticsService
from domain.application.documents import question_payload, utc_timestamp, visible_document
from domain.patterns.exam_states import ExamState, state_from_enum
from domain.persistence.models import (
    ExamAnswerModel,
    ExamSessionDocumentModel,
    ExamSessionModel,
    ExamSessionQuestionModel,
)
from domain.persistence.uow import SQLAlchemyUnitOfWork
from services.adaptive.engine import AdaptiveQuestionSelector


@dataclass
class SessionTransition:
    session: ExamSessionModel
    now: datetime
    completed_at: datetime | None = None

    def transition_to(self, state: ExamState) -> None:
        self.session.state = state.state_enum
        self.session.updated_at = self.now
        self.session.version += 1


@dataclass(frozen=True)
class ReportSession:
    session_id: UUID
    student_id: UUID
    target_question_count: int
    current_difficulty: Difficulty
    completion_reason: CompletionReason


@dataclass(frozen=True)
class EvaluatedAnswer:
    question: QuestionPayload
    is_correct: bool


def session_view(exam: ExamSessionModel) -> ExamSessionOut:
    return ExamSessionOut(
        session_id=exam.id,
        student_id=exam.student_id,
        document_id=exam.document_id,
        state=exam.state,
        mode=exam.mode,
        target_question_count=exam.target_question_count,
        current_question_sequence=exam.current_sequence,
        current_difficulty=exam.current_difficulty,
        created_at=utc_timestamp(exam.created_at),
        completed_at=utc_timestamp(exam.completed_at) if exam.completed_at else None,
    )


def require_state(exam: ExamSessionModel, expected: ExamStateEnum) -> None:
    if exam.state != expected:
        raise InvalidExamTransitionError(f"This action requires an exam in state {expected}.")


def complete_exam(exam: ExamSessionModel, reason: CompletionReason, now: datetime) -> None:
    ctx = SessionTransition(exam, now)
    state_from_enum(ExamStateEnum(exam.state)).complete(ctx, now)
    exam.completed_at = ctx.completed_at
    exam.completion_reason = reason


def ordered_answers(exam: ExamSessionModel) -> list[ExamAnswerModel]:
    return sorted(exam.answers, key=lambda answer: (answer.submitted_at, answer.id))


class ExamApplicationService:
    def __init__(
        self,
        uow: SQLAlchemyUnitOfWork | None = None,
        selector: AdaptiveQuestionSelector | None = None,
        *,
        reveal_practice_answers: bool = True,
    ) -> None:
        self.uow = uow or SQLAlchemyUnitOfWork(write=True)
        self.selector = selector or AdaptiveQuestionSelector()
        self.reveal_practice_answers = reveal_practice_answers

    def _owned_exam(self, actor_id: UUID, session_id: UUID) -> ExamSessionModel:
        exam = self.uow.exam_sessions.get_by_id(session_id)
        if exam is None or exam.student_id != actor_id:
            raise NotFoundError("Exam session not found.")
        return exam

    def create_session(self, actor_id: UUID, request: ExamCreateRequest) -> ExamSessionOut:
        with self.uow:
            visible_document(self.uow.documents, request.document_id, actor_id)
            exam = ExamSessionModel(
                student_id=actor_id,
                document_id=request.document_id,
                mode=request.mode,
                target_question_count=request.target_question_count,
                current_difficulty=request.initial_difficulty,
            )
            self.uow.exam_sessions.add(exam)
            self.uow.session.flush()
            self.uow.session.add(
                ExamSessionDocumentModel(session_id=exam.id, document_id=exam.document_id)
            )
            return session_view(exam)

    def start(self, actor_id: UUID, session_id: UUID) -> ExamSessionOut:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            require_state(exam, ExamStateEnum.CREATED)
            visible_document(self.uow.documents, exam.document_id, actor_id)
            approved = [
                question
                for question in self.uow.questions.list_by_document(exam.document_id)
                if question.review_status == ReviewStatus.APPROVED
            ]
            if not approved:
                raise ConflictError("Approve at least one question before starting the exam.")
            now = datetime.now(UTC)
            exam.session_questions.extend(
                ExamSessionQuestionModel(
                    question=question, sequence_number=index, status="eligible", issued_at=now
                )
                for index, question in enumerate(approved, 1)
            )
            state_from_enum(ExamStateEnum.CREATED).start(SessionTransition(exam, now), now)
            return session_view(exam)

    def next_question(self, actor_id: UUID, session_id: UUID) -> StudentQuestionView | None:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            require_state(exam, ExamStateEnum.IN_PROGRESS)
            pending = next(
                (item for item in exam.session_questions if item.status == "issued"), None
            )
            if pending is None:
                available = sorted(
                    (item for item in exam.session_questions if item.status == "eligible"),
                    key=lambda item: item.sequence_number,
                )
                chosen = self.selector.select_next_question(
                    pool=[question_payload(item.question) for item in available],
                    used_question_ids=set(),
                    target_difficulty=Difficulty(exam.current_difficulty),
                )
                if chosen is None:
                    complete_exam(exam, CompletionReason.POOL_EXHAUSTED, datetime.now(UTC))
                    return None
                pending = next(item for item in available if item.question_id == chosen.question_id)
                exam.current_sequence += 1
                exam.version += 1
                pending.sequence_number = exam.current_sequence
                pending.status = "issued"
                pending.issued_at = datetime.now(UTC)
            return StudentQuestionView.from_payload(
                question_payload(pending.question), pending.sequence_number, exam.id
            )

    def submit_answer(self, actor_id: UUID, submission: AnswerSubmission) -> AnswerReceipt:
        with self.uow:
            exam = self._owned_exam(actor_id, submission.session_id)
            answers = ordered_answers(exam)
            for answer in answers:
                if (
                    answer.client_submission_id or answer.submission_id
                ) == submission.submission_id:
                    if (answer.question_id, answer.selected_index) != (
                        submission.question_id,
                        submission.selected_index,
                    ):
                        raise ConflictError("The submission ID is already in use.")
                    return self._receipt(exam, answer)

            require_state(exam, ExamStateEnum.IN_PROGRESS)
            pending = next(
                (
                    item
                    for item in exam.session_questions
                    if item.status == "issued" and item.question_id == submission.question_id
                ),
                None,
            )
            if pending is None:
                raise ConflictError("The submitted question is not awaiting an answer.")
            question = pending.question
            if submission.selected_index >= len(question.options):
                raise ValidationError("The selected option does not exist.")

            now = datetime.now(UTC)
            is_correct = submission.selected_index == question.correct_index
            history = tuple(answer.is_correct for answer in answers) + (is_correct,)
            exam.current_difficulty = self.selector.determine_next_difficulty(
                Difficulty(exam.current_difficulty), history
            )
            pending.status = "answered"
            exam.version += 1
            if len(history) == exam.target_question_count:
                complete_exam(exam, CompletionReason.TARGET_REACHED, now)
            elif not any(item.status == "eligible" for item in exam.session_questions):
                complete_exam(exam, CompletionReason.POOL_EXHAUSTED, now)

            answer = ExamAnswerModel(
                submission_id=uuid4(),
                client_submission_id=submission.submission_id,
                question=question,
                selected_index=submission.selected_index,
                is_correct=is_correct,
                submitted_at=now,
            )
            receipt = self._receipt(exam, answer)
            answer.receipt = receipt.model_dump(mode="json", exclude_none=True)
            exam.answers.append(answer)
            return receipt

    def _receipt(self, exam: ExamSessionModel, answer: ExamAnswerModel) -> AnswerReceipt:
        if answer.receipt is not None:
            return AnswerReceipt.model_validate(answer.receipt)
        reveal = self.reveal_practice_answers and exam.mode == ExamMode.PRACTICE
        return AnswerReceipt(
            submission_id=answer.client_submission_id or answer.submission_id,
            session_id=exam.id,
            question_id=answer.question.id,
            is_correct=answer.is_correct,
            correct_index=answer.question.correct_index if reveal else None,
            explanation=answer.question.explanation if reveal else None,
            next_difficulty=exam.current_difficulty,
            exam_completed=exam.state in (ExamStateEnum.COMPLETED, ExamStateEnum.GRADED),
        )

    def complete(
        self,
        actor_id: UUID,
        session_id: UUID,
        reason: CompletionReason = CompletionReason.USER_FINISHED,
    ) -> ExamSessionOut:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            if exam.state != ExamStateEnum.COMPLETED:
                require_state(exam, ExamStateEnum.IN_PROGRESS)
                complete_exam(exam, reason, datetime.now(UTC))
            return session_view(exam)

    def _build_result(self, exam: ExamSessionModel, now: datetime) -> dict:
        answers = tuple(
            EvaluatedAnswer(question_payload(answer.question), answer.is_correct)
            for answer in ordered_answers(exam)
        )
        reason = exam.completion_reason
        if reason is None:
            reason = (
                CompletionReason.TARGET_REACHED
                if len(answers) >= exam.target_question_count
                else CompletionReason.USER_FINISHED
            )
        report = AnalyticsService().build_report(
            ReportSession(
                exam.id,
                exam.student_id,
                exam.target_question_count,
                Difficulty(exam.current_difficulty),
                CompletionReason(reason),
            ),
            answers,
            now,
        )
        review_sources = {
            (answer.question.topic, source.document_id, source.page_number, source.excerpt): {
                "topic": answer.question.topic,
                **source.model_dump(mode="json"),
            }
            for answer in answers
            if not answer.is_correct
            for source in answer.question.sources
        }
        return {**report.model_dump(mode="json"), "review_sources": list(review_sources.values())}

    def grade_result(self, actor_id: UUID, session_id: UUID) -> dict:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            if exam.state == ExamStateEnum.GRADED:
                return self._result(exam)
            require_state(exam, ExamStateEnum.COMPLETED)
            now = datetime.now(UTC)
            result = self._build_result(exam, now)
            report = self._report_contract(result)
            state_from_enum(ExamStateEnum.COMPLETED).grade(
                SessionTransition(exam, now), report, now
            )
            exam.result = result
            return result

    @staticmethod
    def _report_contract(result: dict) -> ExamResultReport:
        return ExamResultReport.model_validate(
            {key: value for key, value in result.items() if key != "review_sources"}
        )

    def grade(self, actor_id: UUID, session_id: UUID) -> ExamResultReport:
        return self._report_contract(self.grade_result(actor_id, session_id))

    def _result(self, exam: ExamSessionModel) -> dict:
        return exam.result or self._build_result(exam, utc_timestamp(exam.updated_at))

    def report(self, actor_id: UUID, session_id: UUID) -> dict:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            require_state(exam, ExamStateEnum.GRADED)
            return self._result(exam)

    def status(self, actor_id: UUID, session_id: UUID) -> dict:
        with self.uow:
            exam = self._owned_exam(actor_id, session_id)
            return {
                "session_id": exam.id,
                "state": exam.state,
                "answered_count": len(exam.answers),
                "target_question_count": exam.target_question_count,
            }
