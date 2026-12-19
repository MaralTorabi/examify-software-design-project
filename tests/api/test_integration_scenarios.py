import re
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from api.bootstrap import create_app
from core.config import Settings
from domain.persistence.models import GenerationRunModel, QuestionModel

EDITOR_HEADERS = {"X-Location-Editor-Token": "location-test-token"}


@pytest.fixture
def app(tmp_path):
    settings = Settings(offline_mode=True, location_editor_token="location-test-token")
    return create_app(settings, database_path=tmp_path / "integration.db")


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def register_and_login(client, email):
    credentials = {"email": email, "password": "test-integration-password"}
    assert client.post("/api/v1/auth/register", json=credentials).status_code == 201
    response = client.post("/api/v1/auth/login", json=credentials)
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_map_and_seeded_location_filters(client):
    page = client.get("/map")
    assert page.status_code == 200
    assert 'dir="rtl"' in page.text
    assert "/map" in client.get("/").text
    assert "/api/v1/locations?" in client.get("/static/map.js").text

    response = client.get("/api/v1/locations")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    points = response.json()
    assert len(points) == 5
    assert {point["batch"] for point in points} == {"1", "2", "3"}
    filtered = client.get(
        "/api/v1/locations", params=[("batch", "2"), ("batch", "3"), ("q", "نمونه ۴")]
    )
    assert filtered.json() == [point for point in points if point["label"] == "نقطه نمونه ۴"]
    assert client.get("/api/v1/locations", params={"batch": "invalid"}).status_code == 422
    assert client.get("/api/v1/locations", params={"q": "مورد ناموجود"}).json() == []


def test_add_location_validates_auth_and_persists_across_restart(app):
    body = {"label": "  مرکز کیان  ", "lat": 35.72, "lng": 51.45}
    path = "/api/v1/locations/1"
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 403
        assert client.post(path, json=body, headers={"X-Location-Editor-Token": "wrong"}).status_code == 403
        assert client.post(path, json={**body, "lat": 91}, headers=EDITOR_HEADERS).status_code == 422
        assert client.post(path, json={**body, "label": "  "}, headers=EDITOR_HEADERS).status_code == 422
        added = client.post(path, json=body, headers=EDITOR_HEADERS)
        assert added.status_code == 201
        assert added.json()["label"] == "مرکز کیان"
        assert added.json()["batch"] == "1"
        assert client.post(path, json=body, headers=EDITOR_HEADERS).status_code == 409

    with TestClient(app) as restarted:
        response = restarted.get("/api/v1/locations", params={"q": "مركز كيان", "batch": "1"})
        assert response.json() == [added.json()]
        assert len(restarted.get("/api/v1/locations").json()) == 6


def test_exam_status_tool_requires_ownership_and_reports_progress(client, app):
    config = client.get("/api/v1/assistant/config").json()
    assert config["name"] == "check_exam_status"
    assert config["method"] == "GET"
    assert config["auth"]["value"] == "Bearer {access_token}"
    assert config["faq"]
    assert re.search(r'id="use-live"\s+type="checkbox">', client.get("/").text)

    owner = register_and_login(client, "owner@example.test")
    other = register_and_login(client, "other@example.test")
    document = client.post(
        "/api/v1/documents/from-text",
        headers=owner,
        json={
            "title": "Design",
            "text": "Layered architecture separates application responsibilities. "
            "An adapter translates between two software interfaces. "
            "SQLite stores application data in a local database file. "
            "A repository manages access to persisted domain records.",
        },
    )
    assert document.status_code == 201
    doc_id = document.json()["document_id"]
    questions = client.post(
        f"/api/v1/documents/{doc_id}/generate-questions",
        headers=owner,
        json={"question_count": 1, "language": "en", "use_live": True},
    )
    assert questions.status_code == 200
    assert questions.json()["generation_mode"] == "mock"
    question_id = questions.json()["questions"][0]["question_id"]
    approval = client.post(
        f"/api/v1/questions/{question_id}/review", json={"status": "approved"}, headers=owner
    )
    assert approval.status_code == 200
    exam = client.post(
        "/api/v1/exams", json={"document_id": doc_id, "target_question_count": 1}, headers=owner
    )
    assert exam.status_code == 201
    session_id = exam.json()["session_id"]
    path = config["url"].replace("{session_id}", session_id)
    assert client.get(path).status_code == 401
    assert client.get(path, headers=other).status_code == 404
    initial = client.get(path, headers=owner)
    assert initial.headers["Cache-Control"] == "no-store"
    assert initial.json() == {
        "session_id": session_id, "state": "Created", "answered_count": 0, "target_question_count": 1
    }

    exam_path = f"/api/v1/exams/{session_id}"
    assert client.post(f"{exam_path}/start", headers=owner).status_code == 200
    assert client.get(f"{exam_path}/next-question", headers=owner).status_code == 200
    submitted = client.post(
        f"{exam_path}/submit-answer",
        json={"submission_id": str(uuid4()), "question_id": question_id, "selected_index": 0},
        headers=owner,
    )
    assert submitted.status_code == 200
    final = client.get(path, headers=owner).json()
    assert final == {**initial.json(), "state": "Completed", "answered_count": 1}

    with app.state.session_factory() as session:
        run = session.scalars(select(GenerationRunModel)).one()
        stored_question = session.scalars(select(QuestionModel)).one()
        assert run.generated_count == 1
        assert stored_question.generation_run_id == run.id
        assert stored_question.review_status == "approved"
        assert not any(
            name.startswith("prototype_") for name in inspect(session.get_bind()).get_table_names()
        )
