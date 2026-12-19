import json
import re
import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.schema import CreateTable

from api.auth import hash_password
from api.bootstrap import create_app
from core.config import Settings
from domain.persistence.database import build_engine
from domain.persistence.migrations import ADDITIONS
from domain.persistence.models import Base


def test_upgrades_old_schema_and_imports_prototype_data_once(tmp_path):
    path = tmp_path / "old.db"
    engine = build_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            ddl = str(CreateTable(table).compile(dialect=engine.dialect))
            for column in ADDITIONS.get(table.name, {}):
                ddl = re.sub(rf"\n[^\n]*\b{column}\b[^\n]*", "", ddl)
            connection.exec_driver_sql(re.sub(r",\s*\)\s*$", "\n)", ddl))
    engine.dispose()
    now = datetime.now(UTC).isoformat()
    owner, student, document, exam, first, second, submission = (str(uuid4()) for _ in range(7))
    password = "migration-test-password"
    stored_hash = hash_password(password)

    questions = [
        {
            "question_id": question_id,
            "prompt": f"Question {index}",
            "options": ["Correct", "Incorrect"],
            "correct_index": 0,
            "difficulty": "Medium",
            "explanation": "See source.",
            "topic": "Design",
            "sources": [{"document_id": document, "page_number": 1, "excerpt": "Example source."}],
            "generation_mode": "mock",
            "provider": "offline-mock",
            "created_at": now,
            "review_status": "approved",
        }
        for index, question_id in enumerate((first, second), 1)
    ]
    doc_data = {
        "document_id": document,
        "owner_id": owner,
        "shared_with": [student],
        "title": "Original title",
        "filename": "source.txt",
        "sha256": "a" * 64,
        "size_bytes": 15,
        "status": "Ready",
        "page_count": 1,
        "extracted_page_count": 1,
        "uploaded_at": now,
        "pages": ["Example source."],
        "questions": questions,
    }
    receipt = {
        "submission_id": submission,
        "session_id": exam,
        "question_id": first,
        "is_correct": False,
        "next_difficulty": "Medium",
        "exam_completed": False,
    }
    exam_data = {
        "session_id": exam,
        "student_id": student,
        "document_id": document,
        "state": "InProgress",
        "mode": "practice",
        "target_question_count": 5,
        "current_question_sequence": 2,
        "current_difficulty": "Medium",
        "created_at": now,
        "completed_at": None,
        "issued_question_id": second,
        "pool": {question["question_id"]: question for question in questions},
        "answers": {submission: {"question_id": first, "selected_index": 1, "receipt": receipt}},
    }

    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE prototype_users (id TEXT PRIMARY KEY, email TEXT, password_hash TEXT, created_at TEXT);
            CREATE TABLE prototype_documents (id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE prototype_exams (id TEXT PRIMARY KEY, data TEXT);
        """)
        old.executemany(
            "INSERT INTO prototype_users VALUES (?, ?, ?, ?)",
            [
                (owner, "owner@example.test", stored_hash, now),
                (student, "student@example.test", stored_hash, now),
            ],
        )
        old.execute(
            "INSERT INTO prototype_documents VALUES (?, ?)", (document, json.dumps(doc_data))
        )
        old.execute("INSERT INTO prototype_exams VALUES (?, ?)", (exam, json.dumps(exam_data)))

    app = create_app(Settings(offline_mode=True), database_path=path)
    exam_path = f"/api/v1/exams/{exam}"
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login", json={"email": "student@example.test", "password": password}
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert (
            client.get("/api/v1/documents", headers=headers).json()[0]["title"] == "Original title"
        )
        pending = client.get(exam_path + "/next-question", headers=headers).json()
        assert pending["question_id"] == second
        assert pending["sequence_number"] == 2

        replay = client.post(
            exam_path + "/submit-answer",
            headers=headers,
            json={
                "submission_id": submission,
                "question_id": first,
                "selected_index": 1,
            },
        )
        assert replay.json() == receipt
        accepted = client.post(
            exam_path + "/submit-answer",
            headers=headers,
            json={
                "submission_id": str(uuid4()),
                "question_id": second,
                "selected_index": 0,
            },
        )
        assert accepted.json()["exam_completed"] is True
        report = client.post(exam_path + "/grade", headers=headers).json()
        assert report["completion_reason"] == "pool_exhausted"
        assert report["answered_count"] == 2
        assert report["score_ratio"] == 0.5
        assert len(report["review_sources"]) == 1

    with TestClient(app) as client:
        assert client.get(exam_path + "/report", headers=headers).json() == report

    with sqlite3.connect(path) as migrated:
        counts = {
            table: migrated.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in (
                "users",
                "documents",
                "document_pages",
                "questions",
                "question_sources",
                "document_permissions",
                "exam_sessions",
                "exam_session_documents",
                "exam_session_questions",
                "exam_answers",
            )
        }
        assert counts == {
            "users": 2,
            "documents": 1,
            "document_pages": 1,
            "questions": 2,
            "question_sources": 2,
            "document_permissions": 1,
            "exam_sessions": 1,
            "exam_session_documents": 1,
            "exam_session_questions": 2,
            "exam_answers": 2,
        }
        assert (
            json.loads(migrated.execute("SELECT data FROM prototype_exams").fetchone()[0])
            == exam_data
        )
