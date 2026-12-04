"""Import a course into the database.

uv run python -m clern.content import COURSE_DIR [--check | --force]

Prints one line per task as it is processed, then the problems of every failed task, then
a summary. Exit code 0 when everything is fine, 1 when some task failed, 2 when nothing
could be imported (the content does not load, or the database is unreachable).
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import TextIO

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from clern.config import get_settings
from clern.content.importer import TaskValidator, import_course
from clern.content.report import ImportReport, TaskOutcome, TaskResult
from clern.db.session import create_engine, create_sessionmaker
from clern.judge.pipeline import SandboxJudge
from clern.sandbox.docker import DockerSandbox

STATUS_WIDTH = 20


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
    return parser.parse_args(argv)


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
        )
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


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run(argv))


if __name__ == "__main__":
    sys.exit(main())
