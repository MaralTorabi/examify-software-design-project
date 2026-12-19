from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Request, UploadFile
from pydantic import BaseModel, Field
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from starlette.concurrency import run_in_threadpool

from api.auth import CurrentUser
from api.exception_handlers import UnsupportedFileError, UploadTooLargeError
from api.storage import unit_of_work
from core.errors import NotFoundError, ValidationError
from core.schemas import ExtractedPage, GenerationBatch, GenerationRequest, StudentQuestionView
from core.types import Difficulty, ReviewStatus
from domain.application.documents import (
    question_payload,
    question_record,
    utc_timestamp,
    visible_document,
)
from domain.persistence.models import (
    DocumentModel,
    DocumentPageModel,
    DocumentPermissionModel,
    GenerationRunModel,
)

router = APIRouter(prefix="/api/v1", tags=["documents"])
MAX_SOURCE_CHARACTERS = 200_000


class PastedText(BaseModel):
    title: Annotated[str, Field(min_length=1, max_length=255)]
    text: Annotated[str, Field(min_length=1)]


class ShareRequest(BaseModel):
    email: Annotated[str, Field(min_length=3, max_length=254)]


class GenerateQuestions(BaseModel):
    question_count: Annotated[int, Field(strict=True, ge=1, le=30)] = 8
    difficulty: Difficulty | None = None
    language: Literal["fa", "en"] = "fa"
    use_live: bool = False


class ReviewQuestion(BaseModel):
    status: Literal[ReviewStatus.APPROVED, ReviewStatus.REJECTED]


def document_view(document: DocumentModel, actor_id: UUID):
    return {
        "document_id": document.id,
        "title": document.title or Path(document.filename).stem,
        "filename": document.filename,
        "sha256": document.sha256,
        "size_bytes": document.size_bytes,
        "status": document.status,
        "page_count": document.page_count,
        "extracted_page_count": document.extracted_page_count,
        "uploaded_at": utc_timestamp(document.created_at).isoformat(),
        "is_owner": document.owner_id == actor_id,
        "question_count": len(document.questions),
        "approved_count": sum(
            question.review_status == ReviewStatus.APPROVED for question in document.questions
        ),
    }


def save_source(request, actor_id, title, filename, raw_content, page_texts):
    if not any(text.strip() for text in page_texts):
        raise ValidationError("The document contains no extractable text.")
    if sum(map(len, page_texts)) > MAX_SOURCE_CHARACTERS:
        raise UploadTooLargeError("The extracted text exceeds the prototype limit.")
    doc_id = uuid4()
    document = DocumentModel(
        id=doc_id,
        owner_id=actor_id,
        title=title,
        filename=filename,
        storage_key=f"extracted/{doc_id}",
        sha256=sha256(raw_content).hexdigest(),
        size_bytes=len(raw_content),
        status="Ready",
        page_count=len(page_texts),
        extracted_page_count=sum(bool(text.strip()) for text in page_texts),
        pages=[
            DocumentPageModel(page_number=number, text_content=text)
            for number, text in enumerate(page_texts, 1)
        ],
    )
    with unit_of_work(request, write=True) as uow:
        uow.documents.add(document)
        uow.session.flush()
        return document_view(document, actor_id)


def extract_text(raw_content, extension, max_pages):
    if extension == ".txt":
        try:
            return [raw_content.decode("utf-8-sig")]
        except UnicodeDecodeError as exc:
            raise ValidationError("Text files must use UTF-8 encoding.") from exc
    try:
        reader = PdfReader(BytesIO(raw_content))
        if reader.is_encrypted:
            raise ValidationError("Password-protected PDFs are not supported.")
        if len(reader.pages) > max_pages:
            raise UploadTooLargeError("The PDF has too many pages.")
        pages = []
        extracted_characters = 0
        for page in reader.pages:
            page_text = page.extract_text() or ""
            extracted_characters += len(page_text)
            if extracted_characters > MAX_SOURCE_CHARACTERS:
                raise UploadTooLargeError("The extracted text exceeds the prototype limit.")
            pages.append(page_text)
        return pages
    except (PdfReadError, ValueError, UnicodeError) as exc:
        raise ValidationError("The uploaded PDF could not be read.") from exc


@router.post("/documents/from-text", status_code=201)
def from_text(body: PastedText, request: Request, user: CurrentUser):
    title = body.title.strip()
    if not title:
        raise ValidationError("A title is required.")
    raw = body.text.encode("utf-8")
    if len(raw) > request.app.state.settings.max_pdf_size_bytes:
        raise UploadTooLargeError("The pasted text exceeds the upload limit.")
    return save_source(request, user.id, title, f"{title}.txt", raw, [body.text])


@router.post("/documents/upload", status_code=201)
def upload(request: Request, user: CurrentUser, file: Annotated[UploadFile, File()]):
    filename = Path((file.filename or "").replace(chr(92), "/")).name
    extension = Path(filename).suffix.lower()
    if extension not in {".pdf", ".txt"}:
        raise UnsupportedFileError("Upload a .pdf or .txt file.")
    settings = request.app.state.settings
    raw = file.file.read(settings.max_pdf_size_bytes + 1)
    if len(raw) > settings.max_pdf_size_bytes:
        raise UploadTooLargeError("The file exceeds the upload limit.")
    if not raw:
        raise ValidationError("The uploaded file is empty.")
    pages = extract_text(raw, extension, settings.max_pages)
    return save_source(request, user.id, Path(filename).stem, filename, raw, pages)


@router.get("/documents")
def list_documents(request: Request, user: CurrentUser):
    with unit_of_work(request) as uow:
        return [document_view(document, user.id) for document in uow.documents.list_visible(user.id)]


@router.get("/documents/{doc_id}")
def get_document(doc_id: UUID, request: Request, user: CurrentUser):
    with unit_of_work(request) as uow:
        return document_view(visible_document(uow.documents, doc_id, user.id), user.id)


@router.post("/documents/{doc_id}/share")
def share_document(doc_id: UUID, body: ShareRequest, request: Request, user: CurrentUser):
    email = body.email.strip().casefold()
    with unit_of_work(request, write=True) as uow:
        visible_document(uow.documents, doc_id, user.id, owner_only=True)
        recipient = uow.users.get_by_email(email)
        if recipient is None:
            raise NotFoundError("Recipient not found.")
        if recipient.id != user.id and not uow.documents.is_shared(doc_id, recipient.id):
            uow.session.add(DocumentPermissionModel(document_id=doc_id, user_id=recipient.id))
    return {"document_id": doc_id, "shared_with": email}


def load_pages(request, doc_id, actor_id):
    with unit_of_work(request) as uow:
        document = visible_document(uow.documents, doc_id, actor_id, owner_only=True)
        return tuple(
            ExtractedPage(document_id=doc_id, page_number=page.page_number, text=page.text_content)
            for page in sorted(document.pages, key=lambda page: page.page_number)
            if page.text_content.strip()
        )


def citation_key(question):
    return tuple(
        (source["page_number"], " ".join(source["excerpt"].split()).casefold())
        for source in question["sources"]
    )


def append_questions(request, actor_id, generation: GenerationRequest, batch: GenerationBatch, questions):
    doc_id = generation.document_id
    with unit_of_work(request, write=True) as uow:
        visible_document(uow.documents, doc_id, actor_id, owner_only=True)
        existing = uow.questions.list_by_document(doc_id)
        existing_ids = {str(item.id) for item in existing}
        existing_mock = {
            citation_key(question_payload(item).model_dump(mode="json"))
            for item in existing if item.generation_mode == "mock"
        }
        added = [
            item
            for item in questions
            if item["question_id"] not in existing_ids
            and (item["generation_mode"] != "mock" or citation_key(item) not in existing_mock)
        ]
        warnings = list(batch.warnings)
        if len(added) < len(batch.questions):
            warnings.append("Duplicate or previously generated questions were skipped.")
        run = GenerationRunModel(
            document_id=doc_id,
            requested_count=generation.question_count,
            generated_count=len(added),
            difficulty=generation.difficulty,
            mode=batch.generation_mode,
            provider=batch.provider,
            fallback_reason=batch.fallback_reason,
            warnings=warnings,
        )
        uow.session.add(run)
        uow.session.flush()
        for item in added:
            row = question_record(doc_id, item)
            row.generation_run_id = run.id
            uow.questions.add(row)
    return added, warnings


def format_mock_question(item, language):
    """Use a quotation with a blank so other true source statements are valid distractors."""
    source = item["sources"][0]
    words = source["excerpt"].split()
    start = len(words) // 3
    end = min(start + 3, len(words) - 1)
    answer = " ".join(words[start:end])
    sentence = " ".join([*words[:start], "…", *words[end:]])
    options = []
    used = set()
    correct_index = item["correct_index"]
    for index, option in enumerate(item["options"]):
        if index == correct_index:
            correct_position = len(options)
            options.append(answer)
            continue
        option_words = option.split()
        offset = len(option_words) // 3
        alternate = " ".join(option_words[offset : offset + end - start])
        normalized = alternate.casefold()
        if normalized != answer.casefold() and normalized not in used:
            used.add(normalized)
            options.append(alternate)
    if len(options) < 2:
        # Keep the alternate full statement when the short fragments are identical.
        alternate = next(option for i, option in enumerate(item["options"]) if i != correct_index)
        options.append(alternate)
    page = source["page_number"]
    if language == "fa":
        item["prompt"] = f"با توجه به متن صفحهٔ {page}، جای خالی را پر کنید. «{sentence}»"
        item["explanation"] = f"متن منبع در صفحهٔ {page} آمده است. «{source['excerpt']}»"
    else:
        item["prompt"] = f"Complete the quotation from page {page}. “{sentence}”"
    item["options"] = options
    item["correct_index"] = correct_position


@router.post("/documents/{doc_id}/generate-questions")
async def generate_questions(
    doc_id: UUID, request: Request, user: CurrentUser, body: GenerateQuestions | None = None
):
    body = body or GenerateQuestions()
    pages = await run_in_threadpool(load_pages, request, doc_id, user.id)
    service = (
        request.app.state.live_generation if body.use_live else request.app.state.offline_generation
    )
    generation_request = GenerationRequest(
        document_id=doc_id,
        pages=pages,
        question_count=body.question_count,
        difficulty=body.difficulty or Difficulty.MEDIUM,
        language=body.language,
        seed={None: 0, Difficulty.EASY: 1, Difficulty.MEDIUM: 2, Difficulty.HARD: 3}[
            body.difficulty
        ],
    )
    batch = await service.generate(user.id, generation_request)
    questions = []
    seen = set()
    for question in batch.questions:
        item = question.model_dump(mode="json")
        key = citation_key(item)
        if key in seen:
            continue
        seen.add(key)
        if question.generation_mode == "mock":
            if body.difficulty is None:
                demo_levels = (
                    Difficulty.MEDIUM,
                    Difficulty.MEDIUM,
                    Difficulty.HARD,
                    Difficulty.EASY,
                )
                item["difficulty"] = demo_levels[len(questions) % len(demo_levels)]
            format_mock_question(item, body.language)
        item["review_status"] = ReviewStatus.PENDING
        questions.append(item)
    added, warnings = await run_in_threadpool(
        append_questions, request, user.id, generation_request, batch, questions
    )
    return {
        "generation_mode": batch.generation_mode,
        "provider": batch.provider,
        "fallback_reason": batch.fallback_reason,
        "warnings": warnings,
        "questions": added,
    }


@router.get("/documents/{doc_id}/questions")
def list_questions(doc_id: UUID, request: Request, user: CurrentUser):
    with unit_of_work(request) as uow:
        document = visible_document(uow.documents, doc_id, user.id)
        questions = uow.questions.list_by_document(doc_id)
        if document.owner_id == user.id:
            return [
                {**question_payload(item).model_dump(mode="json"), "review_status": item.review_status}
                for item in questions
            ]
        return [
            StudentQuestionView.from_payload(question_payload(item)).model_dump(mode="json")
            for item in questions if item.review_status == ReviewStatus.APPROVED
        ]


@router.post("/questions/{question_id}/review")
def review_question(question_id: UUID, body: ReviewQuestion, request: Request, user: CurrentUser):
    with unit_of_work(request, write=True) as uow:
        question = uow.questions.get_by_id(question_id)
        if question is None:
            raise NotFoundError("Question not found.")
        visible_document(uow.documents, question.document_id, user.id, owner_only=True)
        question.review_status = body.status
    return {"question_id": question_id, "review_status": body.status}
