"""Submission views (`clern.services.results`) built without the database."""

from __future__ import annotations

from datetime import UTC, datetime

from clern.db import models as db
from clern.judge.result import Efficiency, JudgeResult
from clern.judge.verdicts import Verdict
from clern.services.results import PublicJudgeResult, build_submission_view

from .support import AVERAGE, demo_tasks, judge_result, stored

TASKS = demo_tasks()


def judged_row(result: JudgeResult) -> db.Submission:
    now = datetime.now(UTC)
    return db.Submission(
        id=1,
        task_id=1,
        task_version_id=1,
        kind="submit",
        status="done",
        attempt=1,
        input={"source": "int main(void) { return 0; }\n"},
        source="int main(void) { return 0; }\n",
        verdict=result.verdict.value,
        result=result.model_dump(mode="json"),
        error=None,
        failed_test=result.failed_test,
        cpu_time_ms=None,
        max_rss_kb=None,
        instructions=None,
        created_at=now,
        started_at=now,
        finished_at=now,
    )


def test_judge_result_carries_the_reference_efficiency() -> None:
    view = build_submission_view(judged_row(judge_result(Verdict.OK)), 1, stored(TASKS[AVERAGE]))
    assert isinstance(view.result, PublicJudgeResult)
    assert view.result.efficiency is not None
    # `fake_reference` measures every demo task at these numbers.
    assert view.result.reference_efficiency == Efficiency(
        cpu_time_ms=1.0, max_rss_kb=1024, instructions=10_000
    )


def test_reference_efficiency_is_there_whatever_the_verdict() -> None:
    view = build_submission_view(judged_row(judge_result(Verdict.WA)), 1, stored(TASKS[AVERAGE]))
    assert isinstance(view.result, PublicJudgeResult)
    assert view.result.efficiency is None
    assert view.result.reference_efficiency is not None


def test_no_reference_efficiency_when_the_version_does_not_load() -> None:
    view = build_submission_view(judged_row(judge_result(Verdict.OK)), 1, None)
    assert isinstance(view.result, PublicJudgeResult)
    assert view.result.reference_efficiency is None
