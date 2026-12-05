"""docs/task-format.md must keep up with the code.

Every task type, every key the content models accept, every name of the rule and gating
vocabulary, every checker, standard and problem code must be mentioned in the document
as inline code (`name`), so that adding one to the code without documenting it fails
here. The example files of the document (fenced blocks with `title="..."`) are assembled
into a course that must load and, with Docker, pass validation in the sandbox.
"""

import re
import subprocess
from pathlib import Path
from typing import get_args

import pytest
from pydantic import BaseModel

from clern.content import (
    CODE_DATABASE_ERROR,
    CODE_INVALID_REFERENCE,
    CODE_JUDGE_ERROR,
    CODE_UNSTORABLE_TEXT,
    import_course,
)
from clern.judge.checkers import CheckerSpec, CheckerType
from clern.judge.gating import ALWAYS_ALLOWED
from clern.judge.pipeline import SandboxJudge
from clern.judge.rules import FIXED_RULE_ITEMS, PARAMETRISED_PREFIXES, Rules
from clern.judge.validation import PROBLEM_CODES
from clern.sandbox import DockerSandbox
from clern.sandbox.models import BUILTIN_TYPES
from clern.tasks import TASK_MODELS, Course, Introduces, Lesson, load_course
from clern.tasks.fields import TITLE_MAX
from clern.tasks.loader import (
    COURSE_FILE,
    LESSON_FILE,
    LESSONS_DIR,
    NOTES_FILE,
    SOURCES_DIR,
    STATEMENT_FILE,
    TASK_FILE,
    TASKS_DIR,
    TESTS_DIR,
    WRONG_DIR,
)
from clern.tasks.models import (
    FILE_FIELDS,
    INPUT_LIMIT,
    SOURCE_LIMIT,
    ChoiceOption,
    MatchPair,
    TaskLimits,
    TaskTest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC = REPO_ROOT / "docs" / "task-format.md"
IMAGE = "clern-sandbox:dev"

_CODE_SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
_TITLE = re.compile(r'title="([^"]+)"')


@pytest.fixture(scope="module")
def text() -> str:
    return DOC.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def spans(text: str) -> set[str]:
    """Everything written as inline code in the document."""
    return set(_CODE_SPAN.findall(text))


def fields(model: type[BaseModel], *excluded: str) -> set[str]:
    return set(model.model_fields) - set(excluded)


def assert_documented(names: set[str], spans: set[str], what: str) -> None:
    missing = sorted(names - spans)
    assert not missing, f"{what} not mentioned as inline code in {DOC.name}: {missing}"


# --------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------


def test_every_task_type_has_a_section(text: str) -> None:
    missing = [kind for kind in TASK_MODELS if f"\n### `{kind}`\n" not in text]
    assert not missing, f"no section '### `type`' for: {missing}"


def test_where_concept_labels_show(text: str, spans: set[str]) -> None:
    """Concept labels drive the review schedule and are shown in the statistics' topic
    table: the document must not claim that the learner never sees them."""
    assert "нигде не показываются" not in text
    assert {"/review", "/stats"} <= spans


def test_every_task_key(spans: set[str]) -> None:
    keys = {name for model in TASK_MODELS.values() for name in model.model_fields}
    assert_documented(keys - FILE_FIELDS - {"source_dir"}, spans, "task.yaml keys")
    nested = (
        fields(TaskTest, "input")
        | fields(TaskLimits)
        | fields(CheckerSpec)
        | fields(Rules)
        | fields(ChoiceOption)
        | fields(MatchPair)
    )
    assert_documented(nested, spans, "nested task.yaml keys")


def test_every_course_and_lesson_key(spans: set[str]) -> None:
    assert_documented(fields(Course, "lessons", "source_dir"), spans, "course.yaml keys")
    assert_documented(fields(Lesson, "tasks", "source_dir"), spans, "lesson.yaml keys")
    assert_documented(fields(Introduces), spans, "introduces keys")


def test_every_file_and_directory(spans: set[str]) -> None:
    files = {spec.filename for model in TASK_MODELS.values() for spec in model.FILES}
    files |= {COURSE_FILE, LESSON_FILE, TASK_FILE, STATEMENT_FILE, NOTES_FILE}
    directories = {f"{name}/" for name in (LESSONS_DIR, TASKS_DIR, TESTS_DIR, WRONG_DIR)}
    assert_documented(files | directories | {f"{SOURCES_DIR}/"}, spans, "files")


def test_every_rule_item(spans: set[str]) -> None:
    assert_documented(set(FIXED_RULE_ITEMS), spans, "constructs, groups and derived items")
    assert_documented(set(ALWAYS_ALLOWED), spans, "always allowed constructs")
    assert_documented(set(BUILTIN_TYPES), spans, "built-in type names")
    prefixes = {f"{prefix}:" for prefix in PARAMETRISED_PREFIXES}
    found = {prefix for prefix in prefixes if any(s.startswith(prefix) for s in spans)}
    assert found == prefixes, f"parametrised items not documented: {sorted(prefixes - found)}"


def test_every_checker_and_standard(spans: set[str]) -> None:
    assert_documented(set(get_args(CheckerType)), spans, "checker types")
    standards = get_args(Course.model_fields["std"].annotation)
    assert_documented(set(standards), spans, "language standards")


def test_every_problem_code(spans: set[str]) -> None:
    codes = set(PROBLEM_CODES) | {
        CODE_UNSTORABLE_TEXT,
        CODE_JUDGE_ERROR,
        CODE_INVALID_REFERENCE,
        CODE_DATABASE_ERROR,
    }
    assert_documented(codes, spans, "problem codes")


def test_limits(text: str) -> None:
    assert f"{SOURCE_LIMIT // 1024} КБ" in text
    assert f"{INPUT_LIMIT // (1024 * 1024)} МБ" in text
    assert f"{TITLE_MAX} символов" in text
    for name, info in TaskLimits.model_fields.items():
        bounds = {type(m).__name__: m for m in info.metadata}
        low = bounds["Ge"].ge  # type: ignore[attr-defined]
        high = bounds["Le"].le  # type: ignore[attr-defined]
        row = f"| `{name}` | {info.default} | {low}–{high} |"
        assert row in text, f"the limits table has no row starting {row!r}"


# --------------------------------------------------------------------------------------
# Examples
# --------------------------------------------------------------------------------------


def example_files(text: str) -> dict[str, dict[str, str]]:
    """Heading -> {title -> content} of every fenced block with a `title="..."`."""
    sections: dict[str, dict[str, str]] = {}
    heading = ""
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
            continue
        fence = _FENCE.fullmatch(line)
        if fence is None:
            continue
        body: list[str] = []
        while index < len(lines) and lines[index].rstrip() != fence[1]:
            body.append(lines[index])
            index += 1
        index += 1
        title = _TITLE.search(fence[2])
        if title is not None:
            files = sections.setdefault(heading, {})
            assert title[1] not in files, f"{title[1]} twice under {heading!r}"
            files[title[1]] = "\n".join(body) + "\n"
    return sections


def build_example_course(text: str, root: Path) -> Path:
    sections = example_files(text)
    common: dict[str, str] = {}
    for heading, files in sections.items():
        if not heading.startswith("`"):
            common.update(files)
    (root / LESSONS_DIR / "01-example" / TASKS_DIR).mkdir(parents=True)
    (root / COURSE_FILE).write_text(common[COURSE_FILE], encoding="utf-8")
    (root / LESSONS_DIR / "01-example" / LESSON_FILE).write_text(
        common[LESSON_FILE], encoding="utf-8"
    )
    for number, kind in enumerate(TASK_MODELS, start=1):
        files = sections.get(f"`{kind}`")
        assert files, f"the section of {kind!r} has no example files"
        task_dir = root / LESSONS_DIR / "01-example" / TASKS_DIR / f"{number:02}-{kind}"
        for name, content in files.items():
            (task_dir / name).parent.mkdir(parents=True, exist_ok=True)
            (task_dir / name).write_text(content, encoding="utf-8")
    return root


def test_the_examples_load(text: str, tmp_path: Path) -> None:
    course = load_course(build_example_course(text, tmp_path / "example"))
    (lesson,) = course.lessons
    assert [task.type for task in lesson.tasks] == list(TASK_MODELS)


def _sandbox_unavailable() -> str | None:
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"Docker is not available: {error}"
    if result.returncode != 0:
        return f"the sandbox image {IMAGE} is missing"
    return None


@pytest.mark.docker
@pytest.mark.asyncio(loop_scope="session")
async def test_the_examples_pass_the_sandbox(text: str, tmp_path: Path) -> None:
    reason = _sandbox_unavailable()
    if reason is not None:
        pytest.skip(reason)
    root = build_example_course(text, tmp_path / "example")
    report = await import_course(None, SandboxJudge(DockerSandbox()), root, check_only=True)
    problems = [
        f"{result.name}: {problem}" for result in report.failed for problem in result.problems
    ]
    assert report.loaded, report.content_problems
    assert not problems, "\n".join(problems)
    assert report.counts() == {"valid": len(TASK_MODELS)}
