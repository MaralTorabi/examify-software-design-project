"""Upgrade existing SQLite databases and import the sprint prototype once."""

import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Engine, inspect, select
from sqlalchemy.orm import Session

from core.types import ExamStateEnum, ReviewStatus
from domain.application.documents import question_record
from domain.persistence.models import (
    Base,
    DocumentModel,
    DocumentPageModel,
    DocumentPermissionModel,
    ExamAnswerModel,
    ExamSessionDocumentModel,
    ExamSessionModel,
    ExamSessionQuestionModel,
    QuestionModel,
    UserModel,
)

ADDITIONS = {
    "documents": {"title": "VARCHAR(255)"},
    "questions": {
        "review_status": "VARCHAR(20) NOT NULL DEFAULT 'approved'",
        "generation_run_id": "CHAR(32) REFERENCES generation_runs(id) ON DELETE SET NULL",
    },
    "exam_sessions": {"completion_reason": "VARCHAR(20)", "result": "JSON"},
    "exam_answers": {"client_submission_id": "CHAR(32)", "receipt": "JSON"},
}


def initialize_schema(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        inspector = inspect(connection)
        existing = set(inspector.get_table_names())
        Base.metadata.create_all(connection)
        upgraded_active_exams = False
        for table, additions in ADDITIONS.items():
            columns = {column["name"] for column in inspector.get_columns(table)}
            for name, declaration in additions.items():
                if name not in columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )
                    if name == "completion_reason":
                        upgraded_active_exams = True

        with Session(bind=connection) as session:
            if upgraded_active_exams:
                _upgrade_active_domain_exams(session)
            if {"prototype_users", "prototype_documents", "prototype_exams"} <= existing:
                _import_prototype(session)
            session.flush()


def _upgrade_active_domain_exams(session: Session) -> None:
    exams = session.scalars(
        select(ExamSessionModel).where(ExamSessionModel.state == ExamStateEnum.IN_PROGRESS)
    )
    for exam in exams:
        answered = {answer.question_id for answer in exam.answers}
        issued = {item.question_id for item in exam.session_questions}
        pending = None
        for item in sorted(exam.session_questions, key=lambda item: item.sequence_number):
            if item.question_id in answered:
                item.status = "answered"
            elif pending is None:
                pending = item
                item.status = "issued"
                item.sequence_number = len(answered) + 1
            else:
                item.status = "eligible"
        exam.current_sequence = len(answered) + int(pending is not None)
        questions = session.scalars(
            select(QuestionModel)
            .where(
                QuestionModel.document_id == exam.document_id,
                QuestionModel.review_status == ReviewStatus.APPROVED,
                QuestionModel.id.not_in(issued),
            )
            .order_by(QuestionModel.created_at, QuestionModel.id)
        )
        exam.session_questions.extend(
            ExamSessionQuestionModel(
                question=question,
                sequence_number=index,
                status="eligible",
                issued_at=exam.created_at,
            )
            for index, question in enumerate(questions, 1)
        )
    session.flush()


def _import_prototype(session: Session) -> None:
    connection = session.connection()
    for row in connection.exec_driver_sql("SELECT * FROM prototype_users").mappings():
        user_id = UUID(row["id"])
        if session.get(UserModel, user_id) is None:
            session.add(
                UserModel(
                    id=user_id,
                    email_normalized=row["email"],
                    password_hash=row["password_hash"],
                    created_at=datetime.fromisoformat(row["created_at"]),
                )
            )
    session.flush()

    for (data,) in connection.exec_driver_sql("SELECT data FROM prototype_documents"):
        item = json.loads(data)
        doc_id = UUID(item["document_id"])
        if session.get(DocumentModel, doc_id) is not None:
            continue
        document = DocumentModel(
            id=doc_id,
            owner_id=UUID(item["owner_id"]),
            title=item["title"],
            filename=item["filename"],
            sha256=item["sha256"],
            storage_key=f"extracted/{doc_id}",
            size_bytes=item["size_bytes"],
            status=item["status"],
            page_count=item["page_count"],
            extracted_page_count=item["extracted_page_count"],
            created_at=datetime.fromisoformat(item["uploaded_at"]),
            pages=[
                DocumentPageModel(page_number=number, text_content=text)
                for number, text in enumerate(item["pages"], 1)
            ],
        )
        document.questions = [question_record(doc_id, question) for question in item["questions"]]
        session.add(document)
        session.flush()
        session.add_all(
            DocumentPermissionModel(document_id=doc_id, user_id=UUID(user_id))
            for user_id in item["shared_with"]
        )
    session.flush()

    for (data,) in connection.exec_driver_sql("SELECT data FROM prototype_exams"):
        item = json.loads(data)
        exam_id = UUID(item["session_id"])
        if session.get(ExamSessionModel, exam_id) is None:
            _import_exam(session, item, exam_id)


def _import_exam(session: Session, item: dict, exam_id: UUID) -> None:
    document_id = UUID(item["document_id"])
    created = datetime.fromisoformat(item["created_at"])
    completed = item["completed_at"]
    exam = ExamSessionModel(
        id=exam_id,
        student_id=UUID(item["student_id"]),
        document_id=document_id,
        state=item["state"],
        mode=item["mode"],
        target_question_count=item["target_question_count"],
        current_sequence=item["current_question_sequence"],
        current_difficulty=item["current_difficulty"],
        created_at=created,
        completed_at=datetime.fromisoformat(completed) if completed else None,
        completion_reason=item.get("completion_reason"),
        result=item.get("result"),
    )
    sequence_by_question = {
        answer["question_id"]: sequence
        for sequence, answer in enumerate(item["answers"].values(), 1)
    }
    for rank, question_id in enumerate(item["pool"], 1):
        status, sequence = "eligible", rank
        if question_id in sequence_by_question:
            status, sequence = "answered", sequence_by_question[question_id]
        elif question_id == item["issued_question_id"]:
            status, sequence = "issued", item["current_question_sequence"]
        exam.session_questions.append(
            ExamSessionQuestionModel(
                question_id=UUID(question_id),
                sequence_number=sequence,
                status=status,
                issued_at=created,
            )
        )

    for offset, (submission_id, answer) in enumerate(item["answers"].items(), 1):
        exam.answers.append(
            ExamAnswerModel(
                submission_id=uuid4(),
                client_submission_id=UUID(submission_id),
                question_id=UUID(answer["question_id"]),
                selected_index=answer["selected_index"],
                is_correct=answer["receipt"]["is_correct"],
                receipt=answer["receipt"],
                # The prototype only recorded response order.
                submitted_at=created + timedelta(microseconds=offset),
            )
        )

    session.add(exam)
    session.flush()
    session.add(ExamSessionDocumentModel(session_id=exam_id, document_id=document_id))
