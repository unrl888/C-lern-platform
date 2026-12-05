"""Import a course into the database; turn lecture subtitles into plain text; report what
the learner's work says about a course.

uv run python -m clern.content import COURSE_DIR [--check [--only LESSON[/TASK]]... | --force]
uv run python -m clern.content transcript FILE... [-o OUT]
uv run python -m clern.content feedback COURSE [--lesson LESSON] [--json]

`import` prints one line per task as it is processed, then the problems of every failed
task, then a summary. Exit code 0 when everything is fine, 1 when some task failed, 2 when
nothing could be imported (the content does not load, the database is unreachable, or
`--only` names a lesson or task the course does not have).

`transcript` writes the clean text of the subtitle files (`clern.content.transcript`) to
OUT, or to stdout. Exit code 0, or 2 when a file cannot be read or has no text.

`feedback` prints, per task, the learner's rating and comment and how the task went
(`clern.content.feedback`): a table, or JSON with `--json`. COURSE is the course directory
or the course id. Exit code 0, or 2 when the database is unreachable, the course was never
imported, or it has no such lesson.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from clern.config import get_settings
from clern.content.feedback import FeedbackError, collect, course_id, render_json, render_text
from clern.content.importer import SelectionError, TaskValidator, import_course
from clern.content.report import ImportReport, TaskOutcome, TaskResult
from clern.content.transcript import TranscriptError, transcript
from clern.db.session import create_engine, create_sessionmaker
from clern.judge.pipeline import SandboxJudge
from clern.sandbox.docker import DockerSandbox

STATUS_WIDTH = 20

_MARK_RE = re.compile(r"^\[[0-9:]+\] ", re.MULTILINE)
_FILE_HEADER_RE = re.compile(r"^=== .* ===$", re.MULTILINE)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m clern.content", description="Manage course content in the database."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "import",
        help="validate a course and store it in the database",
        description="Validate every task of a course and store new and changed ones.",
    )
    command.add_argument("course", help="the course directory")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="load and validate every task, write nothing (no database needed)",
    )
    mode.add_argument(
        "--force",
        action="store_true",
        help="also re-validate unchanged tasks and refresh their reference data"
        " (after a compiler or sandbox image change)",
    )
    command.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="LESSON[/TASK]",
        help="with --check: validate only this lesson or task, by directory name"
        " (04-arrays/02-reverse) or id (arrays/reverse); repeatable. The whole course"
        " is still loaded: whether a task is admissible depends on the earlier lessons",
    )
    transcript_command = commands.add_parser(
        "transcript",
        help="turn lecture subtitles into plain text",
        description="Turn subtitle files (.srt, .vtt) and plain transcripts (.txt) into"
        " clean text with a time mark every minute; several files are joined in order.",
    )
    transcript_command.add_argument("files", nargs="+", type=Path, help="the subtitle files")
    transcript_command.add_argument(
        "-o", "--output", type=Path, help="write the text here instead of to stdout"
    )
    feedback_command = commands.add_parser(
        "feedback",
        help="show how the learner rated and did the tasks of a course",
        description="Per task: the learner's rating and comment, attempts and verdicts, hints,"
        " the solution, and the time to solve; per lesson: whether it is closed and how its"
        " ratings add up. Reads the database only.",
    )
    feedback_command.add_argument(
        "course",
        help="the course directory (only its id is read: course.yaml's id, else the directory"
        " name) or the course id",
    )
    feedback_command.add_argument(
        "--lesson",
        metavar="LESSON",
        help="only this lesson: its directory name (04-arrays), id (arrays) or number (4)",
    )
    feedback_command.add_argument("--json", action="store_true", help="print JSON")
    options = parser.parse_args(argv)
    if options.command == "import" and options.only and not options.check:
        command.error(
            "--only works with --check only: an import needs the whole course,"
            " and it skips unchanged tasks anyway"
        )
    return options


# --------------------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------------------


def task_status(result: TaskResult) -> str:
    version = result.version
    match result.outcome:
        case TaskOutcome.NEW | TaskOutcome.UPDATED | TaskOutcome.REFRESHED:
            return f"{result.outcome.value} v{version}"
        case TaskOutcome.REVERTED:
            return f"reverted to v{version}"
        case TaskOutcome.FAILED:
            return "FAILED"
        case _:
            return result.outcome.value


def task_line(result: TaskResult) -> str:
    notes: list[str] = []
    if result.outcome is TaskOutcome.FAILED and result.version is not None:
        notes.append(f"v{result.version} stays current")
    if result.restored:
        notes.append("restored from the archive")
    suffix = f" ({', '.join(notes)})" if notes else ""
    return f"{task_status(result):<{STATUS_WIDTH}} {result.name}{suffix}"


def _indented(text: str, prefix: str) -> str:
    first, *rest = text.rstrip("\n").split("\n")
    continuation = " " * (len(prefix) + 2)
    return "\n".join([prefix + first, *(continuation + line for line in rest)])


def render_problems(report: ImportReport) -> str:
    """Every failed task with its problems; empty when nothing failed."""
    blocks: list[str] = []
    for result in report.failed:
        lines = [f"{result.name} ({result.type}):"]
        lines.extend(_indented(str(problem), "  - ") for problem in result.problems)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_summary(report: ImportReport) -> str:
    counts = report.counts()
    text = f"{report.course}: " + (
        ", ".join(f"{count} {outcome}" for outcome, count in counts.items()) or "no tasks"
    )
    lessons = [
        f"{len(slugs)} {what} ({', '.join(slugs)})"
        for what, slugs in (
            ("added", report.lessons_added),
            ("restored", report.lessons_restored),
            ("archived", report.lessons_archived),
        )
        if slugs
    ]
    if lessons:
        text += "; lessons: " + ", ".join(lessons)
    if report.check_only:
        text += "; check only, nothing was written"
    if report.only:
        text += "; only " + ", ".join(report.only)
    return text


def exit_code(report: ImportReport) -> int:
    if not report.loaded:
        return 2
    return 1 if report.failed else 0


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


async def run(
    argv: Sequence[str] | None = None,
    *,
    judge: TaskValidator | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """The command; `judge` and `session_factory` default to the real ones."""
    options = _parse_args(argv)
    out = out or sys.stdout
    err = err or sys.stderr
    if options.command == "transcript":
        return write_transcript(options.files, options.output, out, err)
    if options.command == "feedback":
        return await write_feedback(options, session_factory, out, err)
    if judge is None:
        judge = SandboxJudge(DockerSandbox())
    engine: AsyncEngine | None = None
    if options.check:
        session_factory = None
    elif session_factory is None:
        engine = create_engine(get_settings())
        session_factory = create_sessionmaker(engine)

    def progress(result: TaskResult) -> None:
        print(task_line(result), file=out, flush=True)

    try:
        report = await import_course(
            session_factory,
            judge,
            options.course,
            check_only=options.check,
            force=options.force,
            on_task=progress,
            only=options.only,
        )
    except SelectionError as error:
        for problem in error.problems:
            print(f"error: --only: {problem}", file=err)
        return 2
    except (SQLAlchemyError, OSError) as error:
        print(f"error: the database failed: {type(error).__name__}: {error}", file=err)
        return 2
    finally:
        if engine is not None:
            await engine.dispose()

    if not report.loaded:
        count = len(report.content_problems)
        print(f"the course does not load ({count} problem{'s' if count != 1 else ''}):", file=out)
        for content_problem in report.content_problems:
            print(f"  {content_problem}", file=out)
        print("nothing was imported", file=out)
        return exit_code(report)
    if problems := render_problems(report):
        print(f"\n{problems}", file=out)
    print(f"\n{render_summary(report)}", file=out)
    return exit_code(report)


async def write_feedback(
    options: argparse.Namespace,
    session_factory: async_sessionmaker[AsyncSession] | None,
    out: TextIO,
    err: TextIO,
) -> int:
    """`feedback`: the report goes to `out`; why there is none, to `err`."""
    course, course_dir = course_id(options.course)
    engine: AsyncEngine | None = None
    if session_factory is None:
        engine = create_engine(get_settings())
        session_factory = create_sessionmaker(engine)
    try:
        report = await collect(
            session_factory, course, lesson=options.lesson, course_dir=course_dir
        )
    except FeedbackError as error:
        print(f"error: {error}", file=err)
        return 2
    except (SQLAlchemyError, OSError) as error:
        first_line = str(error).split("\n", 1)[0]
        print(f"error: the database failed: {type(error).__name__}: {first_line}", file=err)
        print("no feedback: is the database running and migrated? (make db-up migrate)", file=err)
        return 2
    finally:
        if engine is not None:
            await engine.dispose()
    out.write(render_json(report) if options.json else render_text(report))
    return 0


def write_transcript(files: Sequence[Path], output: Path | None, out: TextIO, err: TextIO) -> int:
    """`transcript`: the text goes to `output`, or to `out`; problems to `err`."""
    if output is not None and any(output.resolve() == file.resolve() for file in files):
        print(f"error: {output} is one of the input files", file=err)
        return 2
    try:
        text = transcript(files)
    except TranscriptError as error:
        print(f"error: {error}", file=err)
        return 2
    if output is None:
        out.write(text)
        return 0
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    except OSError as error:
        print(f"error: cannot write {output}: {error.strerror}", file=err)
        return 2
    words = len(_MARK_RE.sub("", _FILE_HEADER_RE.sub("", text)).split())
    marks = len(_MARK_RE.findall(text))
    print(f"{output}: {words} words, {marks} time marks, {len(files)} file(s)", file=out)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run(argv))


if __name__ == "__main__":
    sys.exit(main())
