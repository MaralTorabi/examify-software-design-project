"""Access rules and model conversions for the document catalog."""

from datetime import UTC, datetime
from uuid import UUID

from core.errors import AuthorizationError, NotFoundError
from core.schemas import QuestionPayload, QuestionSourceMeta
from domain.persistence.models import DocumentModel, QuestionModel, QuestionSourceModel
from domain.persistence.repositories import DocumentRepository


def utc_timestamp(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def visible_document(
    documents: DocumentRepository, document_id: UUID, actor_id: UUID, *, owner_only: bool = False
) -> DocumentModel:
    document = documents.get_by_id(document_id)
    if document is None or document.deleted_at is not None:
        raise NotFoundError("Document not found.")
    if document.owner_id != actor_id:
        if not documents.is_shared(document_id, actor_id):
            raise NotFoundError("Document not found.")
        if owner_only:
            raise AuthorizationError("Only the document owner can perform this action.")
    return document


def question_payload(question: QuestionModel) -> QuestionPayload:
    return QuestionPayload(
        question_id=question.id,
        prompt=question.prompt,
        options=tuple(question.options),
        correct_index=question.correct_index,
        difficulty=question.difficulty,
        explanation=question.explanation,
        topic=question.topic,
        sources=tuple(
            QuestionSourceMeta(
                document_id=source.document_id,
                page_number=source.page_number,
                excerpt=source.excerpt,
            )
            for source in question.sources
        ),
        generation_mode=question.generation_mode,
        provider=question.provider,
        created_at=utc_timestamp(question.created_at),
    )


def question_record(document_id: UUID, item: dict) -> QuestionModel:
    return QuestionModel(
        id=UUID(str(item["question_id"])),
        document_id=document_id,
        question_type=item.get("question_type", "multiple_choice"),
        prompt=item["prompt"],
        options=item["options"],
        correct_index=item["correct_index"],
        difficulty=item["difficulty"],
        explanation=item["explanation"],
        topic=item["topic"],
        generation_mode=item["generation_mode"],
        provider=item["provider"],
        created_at=datetime.fromisoformat(item["created_at"]),
        review_status=item["review_status"],
        sources=[
            QuestionSourceModel(
                document_id=UUID(str(source["document_id"])),
                page_number=source["page_number"],
                excerpt=source["excerpt"],
            )
            for source in item["sources"]
        ],
    )
