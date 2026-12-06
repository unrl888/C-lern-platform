"""Task views (`clern.services.views`): what the user may see. Pure, no database."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from clern.db import models as db
from clern.judge.questions import display_output, match_right_items
from clern.services.views import (
    SHUFFLE_TRIES,
    TaskView,
    build_task_view,
    parsons_blocks,
    stable_shuffle,
)
from clern.tasks import (
    ChoiceTask,
    FillTask,
    FixTask,
    FunctionTask,
    MatchPair,
    MatchTask,
    MultiTask,
    ParsonsTask,
    PredictTask,
    ProgramTask,
    ShortTask,
    TaskTest,
)
from clern.tasks.models import BLANK_MARK, CodeTaskBase, Task

from .support import (
    AVERAGE,
    COUNTDOWN,
    DIGIT_SUM,
    FORMAT,
    FUNCTION_TERMS,
    INTEGER_DIVISION,
    PREDICT_OUTPUT,
    RECURSIVE_SUM,
    SECONDS,
    SUM_TO_N,
    TRUE_CONDITIONS,
    demo_tasks,
    expected_output,
    stored,
)

TASKS = demo_tasks()
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def state(*, attempts: int = 0, hints: int = 0, solved: bool = False) -> db.TaskState:
    return db.TaskState(
        task_id=7,
        attempts=attempts,
        hints_revealed=hints,
        first_opened_at=NOW,
        last_opened_at=NOW,
        solved_at=NOW if solved else None,
        solved_attempt=attempts if solved else None,
        solution_viewed_at=None,
        best_submission_id=None,
    )


def view_of(task: Task, task_state: db.TaskState | None = None, version_id: int = 41) -> TaskView:
    row = db.Task(id=7, lesson_id=3, slug=task.id, position=1, archived_at=None)
    lesson = db.Lesson(id=3, course_id=1, slug="lesson", position=1, archived_at=None)
    loaded = stored(task)
    version = db.TaskVersion(id=version_id, task_id=7, version=2)
    return build_task_view(row, lesson, version, loaded, task_state)


def leaves(value: Any) -> Iterator[str]:
    """Every string in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)


def keys(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from keys(item)


# --------------------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------------------

FORBIDDEN_KEYS = frozenset(
    {"correct", "explain", "accept", "harness", "solution", "wrong", "distractors", "reference"}
)


def secrets(name: str, task: Task, revealed_hints: int, solved: bool) -> list[str]:
    """Strings that must not occur anywhere in the view."""
    found: list[str] = []
    found += task.hints[revealed_hints:]
    if task.explanation is not None and not solved:
        found.append(task.explanation)
    if isinstance(task, CodeTaskBase):
        found.append(task.reference_source)
        found += task.wrong.values()
        for index, test in enumerate(task.tests):
            if not test.visible:
                found.append(test.input.decode())
                found.append(expected_output(task.id, index).decode())
    if isinstance(task, FunctionTask):
        found.append(task.harness)
        found.append('while (scanf("%d", &n) == 1) {')
    if isinstance(task, FixTask):
        fixed = [line for line in task.solution.splitlines() if line not in task.template]
        assert fixed, "the fix must change a line"
        found += fixed
    if isinstance(task, FillTask):
        found += task.blanks
    if isinstance(task, ChoiceTask | MultiTask):
        found += [option.explain for option in task.options if option.explain is not None]
    if isinstance(task, ShortTask):
        found += task.accept
    if isinstance(task, PredictTask):
        found += [PREDICT_OUTPUT.decode(), display_output(PREDICT_OUTPUT.decode())]
    if name == COUNTDOWN:
        assert isinstance(task, ParsonsTask)
        found.append("\n".join(task.blocks))
    return found


def assert_no_secrets(name: str, task: Task, view: TaskView, hints: int, solved: bool) -> None:
    data = json.loads(view.model_dump_json())
    assert not FORBIDDEN_KEYS & set(keys(data)), name
    if data["predict"] is not None and data["predict"]["choices"] is not None:
        # The real output is one of the choices, as it must be; nowhere else.
        assert isinstance(task, PredictTask)
        choices = data["predict"].pop("choices")
        assert sorted(item["text"] for item in choices) == sorted(
            [display_output(PREDICT_OUTPUT.decode())]
            + [display_output(text) for text in task.distractors]
        )
    strings = list(leaves(data))
    for secret in secrets(name, task, hints, solved):
        # Short secrets (test inputs such as "0\n") only count as a whole value; longer
        # ones anywhere, as written (a statement may well mention the number 10000).
        hits = [s for s in strings if s in (secret, secret.strip())]
        if len(secret.strip()) >= 3:
            hits += [s for s in strings if secret in s]
        assert not hits, f"{name}: {secret!r} leaks in {hits[:3]!r}"


@pytest.mark.parametrize("name", sorted(TASKS))
@pytest.mark.parametrize(("hints", "solved"), [(0, False), (1, False), (0, True)])
def test_views_of_demo_tasks_hold_no_secrets(name: str, hints: int, solved: bool) -> None:
    task = TASKS[name]
    view = view_of(task, state(attempts=2, hints=hints, solved=solved))
    assert_no_secrets(name, task, view, min(hints, len(task.hints)), solved)


def test_untouched_view_holds_no_secrets() -> None:
    for name, task in TASKS.items():
        assert_no_secrets(name, task, view_of(task, None), 0, False)


@pytest.mark.parametrize(
    ("name", "leak"),
    [
        (AVERAGE, lambda task: task.reference_source),
        (AVERAGE, lambda task: task.hints[1]),
        (AVERAGE, lambda task: expected_output(task.id, 4).decode()),
        (COUNTDOWN, lambda task: "0\n"),  # a hidden input, as a whole value
        (SECONDS, lambda task: task.blanks[2]),
        (RECURSIVE_SUM, lambda task: task.accept[0]),
        (FORMAT, lambda task: task.options[1].explain),
        (INTEGER_DIVISION, lambda task: "3\n2\n-3"),
    ],
)
def test_the_walk_catches_a_leak(name: str, leak: Any) -> None:
    task = TASKS[name]
    view = view_of(task)
    leaky = view.model_copy(update={"hints": [leak(task)]})
    with pytest.raises(AssertionError, match="leaks"):
        assert_no_secrets(name, task, leaky, 0, False)


# --------------------------------------------------------------------------------------
# What a view contains, per type
# --------------------------------------------------------------------------------------


def test_common_fields() -> None:
    task = TASKS[AVERAGE]
    view = view_of(task, state(attempts=3, hints=1))
    assert (view.id, view.slug, view.course_id, view.lesson_id, view.version) == (
        7,
        "average",
        1,
        3,
        2,
    )
    assert (view.type, view.title, view.difficulty) == ("program", task.title, 2)
    assert view.concepts == task.concepts
    assert view.statement == task.statement
    assert view.hints_total == 2
    assert view.hints == task.hints[:1]
    assert view.explanation is None
    assert view.solution_available
    assert view.progress.status == "attempted"
    assert view.progress.attempts == 3
    assert not view.archived


def test_explanation_after_solving() -> None:
    task = TASKS[AVERAGE]
    assert view_of(task, state(attempts=1, solved=True)).explanation == task.explanation
    assert view_of(task, state(attempts=1, solved=True)).progress.status == "solved"
    assert view_of(task, None).progress.status == "untouched"


def test_more_hints_revealed_than_exist() -> None:
    task = TASKS[AVERAGE]
    assert view_of(task, state(hints=9)).hints == task.hints


def test_program() -> None:
    task = TASKS[AVERAGE]
    assert isinstance(task, ProgramTask)
    view = view_of(task)
    assert view.code is not None
    assert view.code.starter == task.template
    assert view.code.function is None
    assert [test.index for test in view.code.tests] == [0, 1]
    first = view.code.tests[0]
    assert first.name == "равные числа"
    assert first.input == "2 2 2\n"
    assert first.expected == expected_output("average", 0).decode()
    assert view.code.hidden_tests == 3
    assert view.code.checker == task.checker
    assert view.code.limits == task.limits
    assert (view.parsons, view.predict, view.options, view.match) == (None, None, None, None)


def test_rules_are_shown() -> None:
    view = view_of(TASKS["functions/binary"])
    assert view.code is not None
    assert view.code.rules.require == ["recursion"]
    assert view.code.rules.forbid == ["loop"]


def test_function_shows_the_implicit_rule_not_the_harness() -> None:
    task = TASKS[DIGIT_SUM]
    assert isinstance(task, FunctionTask)
    view = view_of(task)
    assert view.code is not None
    assert view.code.function == "digit_sum"
    assert "function:digit_sum" in view.code.rules.require
    assert view.code.starter == task.starter


def test_fix_starts_from_the_broken_program() -> None:
    task = TASKS[SUM_TO_N]
    assert isinstance(task, FixTask)
    view = view_of(task)
    assert view.code is not None
    assert view.code.starter == task.template


def test_fill() -> None:
    task = TASKS[SECONDS]
    assert isinstance(task, FillTask)
    view = view_of(task)
    assert view.code is not None
    # The program as the editor shows it: a comment where each blank is, no `{{N}}`.
    assert view.code.starter == task.starter
    assert view.code.starter.count(BLANK_MARK) == 3
    assert "int hours = total /* ваш код */;" in view.code.starter
    assert "{{" not in view.code.starter
    for filling in task.blanks:
        assert filling not in view.model_dump_json()


def test_parsons() -> None:
    task = TASKS[COUNTDOWN]
    assert isinstance(task, ParsonsTask)
    view = view_of(task)
    assert view.parsons is not None
    shown = view.parsons.blocks
    canonical = parsons_blocks(task)
    assert sorted(item.id for item in shown) == list(range(len(task.blocks) + 2))
    for item in shown:
        assert item.text == canonical[item.id].text
        assert item.text == item.text.strip()  # no indentation to single out distractors
    assert {item.text for item in shown} >= {"n++;", "while (n >= 0) {"}
    assert view.code is not None
    assert view.code.starter == ""


def test_predict_with_choices() -> None:
    task = TASKS[INTEGER_DIVISION]
    assert isinstance(task, PredictTask)
    view = view_of(task)
    assert view.predict is not None
    assert view.predict.code == task.code
    assert view.predict.choices is not None
    assert len(view.predict.choices) == 3
    assert view.code is None
    assert not view.solution_available


def test_predict_free_text() -> None:
    task = TASKS[INTEGER_DIVISION].model_copy(update={"distractors": []})
    view = view_of(task)
    assert view.predict is not None
    assert view.predict.choices is None


def test_choice_and_multi_options_are_shuffled_and_keep_their_ids() -> None:
    for name in (FORMAT, TRUE_CONDITIONS):
        task = TASKS[name]
        assert isinstance(task, ChoiceTask | MultiTask)
        authored = [(index, option.text) for index, option in enumerate(task.options)]
        shown = []
        for attempts in range(6):
            view = view_of(task, state(attempts=attempts))
            assert view.options is not None
            order = [(item.id, item.text) for item in view.options]
            # The id of an option is its authored index, wherever it is shown.
            assert sorted(order) == authored
            shown.append(order)
        # The author's order (the right option first, as a rule) is not the one on screen.
        assert any(order != authored for order in shown)
        assert len({tuple(order) for order in shown}) > 1


def test_match() -> None:
    task = TASKS[FUNCTION_TERMS]
    assert isinstance(task, MatchTask)
    view = view_of(task)
    assert view.match is not None
    assert [(item.id, item.text) for item in view.match.left] == [
        (index, pair.left) for index, pair in enumerate(task.pairs)
    ]
    right = match_right_items(task)
    assert sorted(item.id for item in view.match.right) == list(range(5))
    for item in view.match.right:
        assert item.text == right[item.id]


def test_short_shows_nothing_extra() -> None:
    view = view_of(TASKS[RECURSIVE_SUM])
    assert (view.code, view.options, view.match, view.predict) == (None, None, None, None)
    assert not view.solution_available


# --------------------------------------------------------------------------------------
# Shuffling
# --------------------------------------------------------------------------------------


def orders(view: TaskView) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    if view.parsons is not None:
        found["parsons"] = [item.id for item in view.parsons.blocks]
    if view.match is not None:
        found["match"] = [item.id for item in view.match.right]
    if view.predict is not None and view.predict.choices is not None:
        found["predict"] = [item.id for item in view.predict.choices]
    if view.options is not None:
        found["options"] = [item.id for item in view.options]
    return found


@pytest.mark.parametrize(
    "name", [COUNTDOWN, FUNCTION_TERMS, INTEGER_DIVISION, FORMAT, TRUE_CONDITIONS]
)
def test_shuffle_is_stable_across_reloads(name: str) -> None:
    task = TASKS[name]
    first = orders(view_of(task, state(attempts=1)))
    assert first
    assert orders(view_of(task, state(attempts=1))) == first


@pytest.mark.parametrize(
    "name", [COUNTDOWN, FUNCTION_TERMS, INTEGER_DIVISION, FORMAT, TRUE_CONDITIONS]
)
def test_shuffle_changes_after_an_attempt(name: str) -> None:
    task = TASKS[name]
    seen = {json.dumps(orders(view_of(task, state(attempts=attempts)))) for attempts in range(6)}
    assert len(seen) > 1


def test_shuffle_depends_on_the_version() -> None:
    task = TASKS[COUNTDOWN]
    assert orders(view_of(task, version_id=1)) != orders(view_of(task, version_id=2))


def test_ids_name_the_same_item_in_every_order() -> None:
    task = TASKS[FUNCTION_TERMS]
    texts: dict[int, str] = {}
    for attempts in range(5):
        view = view_of(task, state(attempts=attempts))
        assert view.match is not None
        for item in view.match.right:
            assert texts.setdefault(item.id, item.text) == item.text


def tiny_parsons() -> ParsonsTask:
    return ParsonsTask(
        id="tiny",
        title="Tiny",
        difficulty=1,
        concepts=["loops"],
        statement="Arrange.",
        tests=[TaskTest(stdin="1\n")],
        solution="first();\nsecond();\n",
    )


def test_parsons_never_shows_the_solution_order() -> None:
    task = tiny_parsons()
    for attempts in range(40):
        view = view_of(task, state(attempts=attempts))
        assert view.parsons is not None
        assert [item.text for item in view.parsons.blocks] == ["second();", "first();"]


def test_match_never_faces_every_partner() -> None:
    task = MatchTask(
        id="pairs",
        title="Pairs",
        difficulty=1,
        concepts=["functions"],
        statement="Match.",
        pairs=[MatchPair(left="a", right="x"), MatchPair(left="b", right="y")],
    )
    for attempts in range(40):
        view = view_of(task, state(attempts=attempts))
        assert view.match is not None
        assert [item.text for item in view.match.right] == ["y", "x"]


def test_stable_shuffle_gives_up_when_every_order_reveals() -> None:
    calls: list[list[int]] = []

    def always(order: list[int]) -> bool:
        calls.append(order)
        return True

    result = stable_shuffle([1, 2, 3], "seed", always)
    assert sorted(result) == [1, 2, 3]
    assert len(calls) == SHUFFLE_TRIES
