"""`SandboxJudge.validate` against a routing fake sandbox (no Docker): every problem code."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest

from clern.judge import validation as v
from clern.judge.result import PredictReference, ReferenceData, TaskValidation
from clern.judge.rules import Rules
from clern.sandbox.base import SandboxError
from clern.sandbox.models import Job, Report, RunStatus
from clern.sandbox.presets import SANITIZER_EXIT_CODE
from clern.tasks import PredictTask, TaskLimits, TaskTest

if TYPE_CHECKING:
    from conftest import Answer, Kit

PROGRAM = '#include <stdio.h>\n\nint main(void)\n{\n    printf("42\\n");\n    return 0;\n}\n'


def router(
    kit: type[Kit],
    *,
    debug: Callable[[Job], Report] | None = None,
    release: Callable[[Job], Report] | None = None,
    others: Callable[[Job], Report] | None = None,
    reference_source: str | None = None,
) -> Callable[[Job], Report]:
    """Reference jobs get `debug`/`release`; any other source (wrong solutions, the
    starter) gets `others`, by default a wrong answer."""
    reference_source = reference_source or kit.SOLUTION
    debug = debug or kit.Answer(runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"2\n")])
    release = release or kit.Answer(
        runs=[kit.Run(stdout=b"1\n", instructions=100), kit.Run(stdout=b"2\n", instructions=200)]
    )
    others = others or kit.Answer(runs=[kit.Run(stdout=b"nope\n")])

    def route(job: Job) -> Report:
        if job.files["solution.c"] != reference_source:
            return others(job)
        return debug(job) if job.run_env else release(job)

    return route


async def validate(
    kit: type[Kit], task: object, route: Callable[[Job], Report]
) -> tuple[TaskValidation, list[Job]]:
    course = kit.make_course(task)
    sandbox = kit.RoutingSandbox(route)
    validation = await kit.judge(sandbox).validate(course, course.lessons[0], task)  # type: ignore[arg-type]
    return validation, sandbox.jobs


def codes(validation: TaskValidation) -> list[str]:
    return [problem.code for problem in validation.problems]


def answer(kit: type[Kit], *outputs: bytes, **run: object) -> Answer:
    return kit.Answer(runs=[kit.Run(stdout=out, **run) for out in outputs])  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# Code tasks
# --------------------------------------------------------------------------------------


async def test_a_sound_task_gets_its_reference_data(kit: type[Kit]) -> None:
    task = kit.make_task(wrong={"off.c": "int main(void) { return 1; }\n"}, template="// start\n")
    validation, jobs = await validate(kit, task, router(kit))
    assert validation.ok, validation.problems
    reference = validation.reference
    assert isinstance(reference, ReferenceData)
    assert reference.expected == [b"1\n", b"2\n"]
    assert reference.efficiency.instructions == 300
    assert reference.facts == kit.make_facts()
    # reference debug + release, then the wrong solution and the starter (debug only: WA)
    assert len(jobs) == 4
    debug, release = jobs[:2]
    assert debug.limits.output_bytes == 8 * 1024 * 1024  # output not known yet
    assert release.count_instructions
    assert release.limits.cpu_time_ms == task.limits.cpu_time_ms


async def test_sandbox_failure(kit: type[Kit]) -> None:
    def broken(job: Job) -> Report:
        raise SandboxError("docker is gone")

    validation, _ = await validate(kit, kit.make_task(), broken)
    assert codes(validation) == [v.SANDBOX_ERROR]
    assert "docker is gone" in validation.problems[0].detail
    assert validation.reference is None


async def test_a_supervisor_error_is_a_sandbox_problem(kit: type[Kit]) -> None:
    route = router(kit, release=kit.Answer(error="internal error: boom"))
    validation, _ = await validate(kit, kit.make_task(), route)
    assert codes(validation) == [v.SANDBOX_ERROR]
    assert "release phase" in validation.problems[0].detail


async def test_duplicate_tests(kit: type[Kit]) -> None:
    tests = [
        TaskTest(stdin="1\n", name="a"),
        TaskTest(stdin="2\n"),
        TaskTest(stdin="1\n", name="c"),
        TaskTest(stdin="1\n", args=["x"]),  # different arguments: fine
    ]
    route = router(kit, debug=answer(kit, b"1\n"), release=answer(kit, b"1\n"))
    validation, _ = await validate(kit, kit.make_task(tests=tests), route)
    assert codes(validation) == [v.DUPLICATE_TEST]
    assert validation.problems[0].detail == (
        "tests[2] (c) has the same input and arguments as tests[0] (a)"
    )


async def test_empty_expected_output(kit: type[Kit]) -> None:
    route = router(kit, debug=answer(kit, b"1\n", b" \n"), release=answer(kit, b"1\n", b" \n"))
    validation, _ = await validate(kit, kit.make_task(), route)
    assert codes(validation) == [v.EMPTY_EXPECTED_OUTPUT]
    assert validation.problems[0].detail.startswith("tests[1]")


async def test_compile_error(kit: type[Kit]) -> None:
    route = router(kit, debug=kit.Answer(compile_ok=False, compile_output="error: oops"))
    validation, jobs = await validate(kit, kit.make_task(), route)
    assert codes(validation) == [v.REFERENCE_COMPILE_ERROR]
    assert "error: oops" in validation.problems[0].detail
    assert len(jobs) == 1


async def test_warnings_are_problems_once_per_text(kit: type[Kit]) -> None:
    warning = "solution.c:3:9: warning: unused variable 'x' [-Wunused-variable]"
    debug = answer(kit, b"1\n", b"2\n")
    debug.compile_output = warning
    release = answer(kit, b"1\n", b"2\n")
    release.compile_output = warning
    validation, _ = await validate(kit, kit.make_task(), router(kit, debug=debug, release=release))
    assert codes(validation) == [v.REFERENCE_COMPILER_OUTPUT]
    assert warning in validation.problems[0].detail
    # -O2 can warn about more than -O0: a different text is reported too
    release.compile_output = "warning: 'x' may be used uninitialized"
    validation, _ = await validate(kit, kit.make_task(), router(kit, debug=debug, release=release))
    assert codes(validation) == [v.REFERENCE_COMPILER_OUTPUT] * 2


async def test_analysis_error(kit: type[Kit]) -> None:
    debug = answer(kit, b"1\n", b"2\n")
    debug.facts = None
    validation, _ = await validate(kit, kit.make_task(), router(kit, debug=debug))
    assert codes(validation) == [v.REFERENCE_ANALYSIS_ERROR]


async def test_rule_violation(kit: type[Kit]) -> None:
    debug = answer(kit, b"1\n", b"2\n")
    debug.facts = kit.make_facts(constructs={"function_def": [3]})
    task = kit.make_task(rules=Rules(require=["op:*"]))
    validation, _ = await validate(kit, task, router(kit, debug=debug))
    assert codes(validation) == [v.REFERENCE_RULE_VIOLATION]
    assert validation.problems[0].detail == "require 'op:*': not used"


async def test_not_introduced(kit: type[Kit]) -> None:
    debug = answer(kit, b"1\n", b"2\n")
    debug.facts = kit.make_facts(
        constructs={"function_def": [3], "for": [5, 7], "op:<": [5]},
        calls={"printf": [6], "sqrt": [6]},
        includes=["stdio.h", "math.h"],
    )
    validation, _ = await validate(kit, kit.make_task(), router(kit, debug=debug))
    assert codes(validation) == [v.REFERENCE_NOT_INTRODUCED] * 4
    details = [problem.detail for problem in validation.problems]
    assert (
        details[0]
        == "item 'for' on lines 5, 7 is not introduced by lesson 'lesson' or an earlier one"
    )
    assert details[1].startswith("item 'op:<' on line 5")
    assert details[2].startswith("header 'math.h' is not introduced")
    assert details[3].startswith("function 'sqrt' on line 6")


@pytest.mark.parametrize(
    ("run", "code", "detail"),
    [
        ({"exit_code": 3}, v.REFERENCE_RUNTIME_ERROR, "tests[1], debug phase: exit code 3"),
        (
            {"status": RunStatus.SIGNALED, "exit_code": None, "signal": 11},
            v.REFERENCE_RUNTIME_ERROR,
            "tests[1], debug phase: killed by signal 11",
        ),
        (
            {"status": RunStatus.OUTPUT_LIMIT, "exit_code": None},
            v.REFERENCE_OUTPUT_TRUNCATED,
            "tests[1], debug phase: output_limit",
        ),
        (
            {"status": RunStatus.TIME_LIMIT, "exit_code": None},
            v.REFERENCE_TIME_LIMIT,
            "tests[1], debug phase: time_limit",
        ),
        (
            {"status": RunStatus.MEMORY_LIMIT, "exit_code": None},
            v.REFERENCE_MEMORY_LIMIT,
            "tests[1], debug phase: memory_limit",
        ),
    ],
)
async def test_debug_runs_must_be_clean(
    kit: type[Kit], run: dict[str, object], code: str, detail: str
) -> None:
    debug = kit.Answer(runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"2\n", **run)])  # type: ignore[arg-type]
    validation, jobs = await validate(kit, kit.make_task(), router(kit, debug=debug))
    assert codes(validation) == [code]
    assert validation.problems[0].detail.startswith(detail)
    assert len(jobs) == 1  # no release phase for a broken reference


async def test_sanitizer_finding(kit: type[Kit]) -> None:
    run = kit.Run(stderr=kit.fixture_stderr("signed_overflow"), exit_code=SANITIZER_EXIT_CODE)
    debug = kit.Answer(runs=[kit.Run(stdout=b"1\n"), run])
    validation, _ = await validate(kit, kit.make_task(), router(kit, debug=debug))
    assert codes(validation) == [v.REFERENCE_SANITIZER_FINDING]
    assert validation.problems[0].detail.startswith(
        "tests[1], debug phase: integer_overflow at solution.c:"
    )


async def test_release_runs_must_be_clean(kit: type[Kit]) -> None:
    release = kit.Answer(
        runs=[kit.Run(stdout=b"1\n"), kit.Run(status=RunStatus.TIME_LIMIT, exit_code=None)]
    )
    validation, _ = await validate(kit, kit.make_task(), router(kit, release=release))
    assert codes(validation) == [v.REFERENCE_TIME_LIMIT]
    assert "release phase" in validation.problems[0].detail


async def test_headroom(kit: type[Kit]) -> None:
    task = kit.make_task(limits=TaskLimits(cpu_time_ms=100, memory_mb=10))
    release = kit.Answer(
        runs=[
            kit.Run(stdout=b"1\n", cpu_time_ms=50.0, max_rss_kb=5 * 1024),  # exactly half: fine
            kit.Run(stdout=b"2\n", cpu_time_ms=51.0, max_rss_kb=5 * 1024 + 1),
        ]
    )
    validation, _ = await validate(kit, task, router(kit, release=release))
    assert codes(validation) == [v.REFERENCE_SLOW, v.REFERENCE_MEMORY_HEAVY]
    assert validation.problems[0].detail == (
        "tests[1]: 51 ms of CPU, more than 50% of the 100 ms limit"
    )


async def test_unstable_reference(kit: type[Kit]) -> None:
    release = answer(kit, b"1\n", b"3\n")
    validation, _ = await validate(kit, kit.make_task(), router(kit, release=release))
    assert codes(validation) == [v.REFERENCE_UNSTABLE]
    assert validation.problems[0].detail.startswith("tests[1]: ")


async def test_agreement_uses_the_tasks_checker(kit: type[Kit]) -> None:
    task = kit.make_task(checker="tokens")
    release = answer(kit, b"1\n", b"2   \n\n")
    validation, _ = await validate(kit, task, router(kit, release=release))
    assert validation.ok
    assert isinstance(validation.reference, ReferenceData)
    assert validation.reference.expected == [b"1\n", b"2   \n\n"]  # the release outputs


async def test_a_wrong_solution_that_passes(kit: type[Kit]) -> None:
    task = kit.make_task(wrong={"a.c": "// a\n", "b.c": "// b\n"})
    passing = kit.Answer(runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"2\n")])
    route = router(kit, others=passing)
    validation, jobs = await validate(kit, task, route)
    assert codes(validation) == [v.WRONG_SOLUTION_PASSED, v.WRONG_SOLUTION_PASSED]
    assert [p.detail for p in validation.problems] == [
        "wrong/a.c passes every test",
        "wrong/b.c passes every test",
    ]
    assert validation.reference is None
    assert len(jobs) == 2 + 2 * 2  # both phases for each passing wrong solution


async def test_a_wrong_solution_that_does_not_compile(kit: type[Kit]) -> None:
    task = kit.make_task(wrong={"typo.c": "int main(void) { return 0 }\n"})
    route = router(kit, others=kit.Answer(compile_ok=False, compile_output="error"))
    validation, _ = await validate(kit, task, route)
    assert codes(validation) == [v.WRONG_SOLUTION_DOES_NOT_COMPILE]


async def test_a_wrong_solution_that_fails_only_a_rule_is_fine(kit: type[Kit]) -> None:
    task = kit.make_task(wrong={"loop.c": "// for\n"}, rules=Rules(forbid=["for"]))
    passing_with_loop = kit.Answer(
        runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"2\n")],
        facts=kit.make_facts(constructs={"function_def": [3], "for": [4]}),
    )
    validation, _ = await validate(kit, task, router(kit, others=passing_with_loop))
    assert validation.ok, validation.problems


async def test_a_starter_that_passes(kit: type[Kit]) -> None:
    task = kit.make_task(template="int main(void) { /* already done */ }\n")
    passing = kit.Answer(runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"2\n")])
    validation, _ = await validate(kit, task, router(kit, others=passing))
    assert codes(validation) == [v.STARTER_PASSES]


async def test_a_starter_that_does_not_compile_is_fine(kit: type[Kit]) -> None:
    task = kit.make_task(template="int main(void) { {{1}} }\n")
    route = router(kit, others=kit.Answer(compile_ok=False, compile_output="error"))
    validation, _ = await validate(kit, task, route)
    assert validation.ok


async def test_judging_failures_of_wrong_solutions_are_sandbox_problems(kit: type[Kit]) -> None:
    task = kit.make_task(wrong={"a.c": "// a\n"}, template="// t\n")
    validation, _ = await validate(kit, task, router(kit, others=kit.Answer(error="boom")))
    assert codes(validation) == [v.SANDBOX_ERROR, v.SANDBOX_ERROR]
    assert validation.problems[0].detail.startswith("wrong/a.c: supervisor_error: boom")
    assert validation.problems[1].detail.startswith("starter: supervisor_error: boom")


async def test_every_problem_is_reported_at_once(kit: type[Kit]) -> None:
    tests = [TaskTest(stdin="1\n"), TaskTest(stdin="1\n")]
    debug = answer(kit, b"1\n")
    debug.compile_output = "warning: x"
    debug.facts = kit.make_facts(constructs={"function_def": [3], "if": [4]})
    task = kit.make_task(tests=tests, wrong={"w.c": "// w\n"}, rules=Rules(forbid=["if"]))
    passing = answer(kit, b"1\n")
    route = router(kit, debug=debug, release=answer(kit, b"1\n"), others=passing)
    validation, _ = await validate(kit, task, route)
    assert codes(validation) == [
        v.DUPLICATE_TEST,
        v.REFERENCE_RULE_VIOLATION,
        v.REFERENCE_NOT_INTRODUCED,
        v.REFERENCE_COMPILER_OUTPUT,
        v.WRONG_SOLUTION_PASSED,
    ]


def test_problem_codes_are_unique_strings() -> None:
    assert len(v.PROBLEM_CODES) == 20
    assert all(code == code.lower() and " " not in code for code in v.PROBLEM_CODES)


# --------------------------------------------------------------------------------------
# Predict tasks
# --------------------------------------------------------------------------------------


def predict_task(**extra: object) -> PredictTask:
    return PredictTask(
        id="guess",
        title="Guess",
        difficulty=1,
        concepts=["output"],
        statement="What does it print?",
        code=PROGRAM,
        **extra,
    )


def predict_route(
    kit: type[Kit], debug: bytes = b"42\n", release: bytes = b"42\n", **run: object
) -> Callable[[Job], Report]:
    return router(
        kit,
        debug=answer(kit, debug, **run),
        release=answer(kit, release),
        reference_source=PROGRAM,
    )


async def test_a_sound_predict_task(kit: type[Kit]) -> None:
    task = predict_task(stdin="5\n", distractors=["41\n", "42.0\n"])
    validation, jobs = await validate(kit, task, predict_route(kit))
    assert validation.ok, validation.problems
    assert validation.reference == PredictReference(expected=b"42\n")
    debug, release = jobs
    assert debug.analysis is not None
    assert [t.stdin for t in debug.tests] == [b"5\n"]
    assert not release.count_instructions


async def test_a_distractor_that_is_the_answer(kit: type[Kit]) -> None:
    task = predict_task(distractors=["41\n", "42  \n"])  # the lines checker ignores trailing spaces
    validation, _ = await validate(kit, task, predict_route(kit))
    assert codes(validation) == [v.DISTRACTOR_MATCHES_OUTPUT]
    assert validation.problems[0].detail.startswith("distractors[1] ")


async def test_predict_outputs_must_be_identical(kit: type[Kit]) -> None:
    validation, _ = await validate(kit, predict_task(), predict_route(kit, release=b"42 \n"))
    assert codes(validation) == [v.REFERENCE_UNSTABLE]


async def test_predict_output_must_not_be_empty(kit: type[Kit]) -> None:
    validation, _ = await validate(kit, predict_task(), predict_route(kit, debug=b"", release=b""))
    assert codes(validation) == [v.EMPTY_EXPECTED_OUTPUT]


async def test_predict_program_must_exit_cleanly(kit: type[Kit]) -> None:
    validation, jobs = await validate(kit, predict_task(), predict_route(kit, exit_code=1))
    assert codes(validation) == [v.REFERENCE_RUNTIME_ERROR]
    assert len(jobs) == 1


async def test_predict_program_is_gated(kit: type[Kit]) -> None:
    route = router(
        kit,
        debug=kit.Answer(
            runs=[kit.Run(stdout=b"42\n")],
            facts=kit.make_facts(constructs={"function_def": [3], "while": [4]}),
        ),
        release=answer(kit, b"42\n"),
        reference_source=PROGRAM,
    )
    validation, _ = await validate(kit, predict_task(), route)
    assert codes(validation) == [v.REFERENCE_NOT_INTRODUCED]
