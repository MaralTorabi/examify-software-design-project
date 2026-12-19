from datetime import UTC, datetime
from uuid import uuid4

from core.schemas import ExamResultReport
from core.types import CompletionReason, Difficulty
from domain.analytics.analytics_service import AnalyticsService
from domain.application.exam_service import ReportSession


def test_empty_completed_exam_returns_validated_report():
    report = AnalyticsService().build_report(
        ReportSession(uuid4(), uuid4(), 5, Difficulty.MEDIUM, CompletionReason.USER_FINISHED),
        (),
        datetime.now(UTC),
    )
    assert isinstance(report, ExamResultReport)
    assert report.answered_count == 0
    assert report.score_ratio is None
