"""Run one C file in the sandbox by hand and print what happened.

uv run python -m clern.sandbox path/to/file.c [--stdin-file F] [--sanitize]
    [--instructions] [--analyze] [--arg ARG ...] [--image IMAGE]
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path

from clern.sandbox.base import SandboxError
from clern.sandbox.docker import DockerSandbox, SandboxSettings
from clern.sandbox.models import (
    Analysis,
    Build,
    CompileResult,
    Job,
    Limits,
    Report,
    RunStatus,
    TestCase,
    TestResult,
)
from clern.sandbox.presets import (
    DEFAULT_FLAGS,
    SANITIZE_FLAGS,
    SANITIZE_MEMORY_KB,
    SANITIZER_RUN_ENV,
)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m clern.sandbox",
        description="Compile and run one C file in the sandbox container.",
    )
    parser.add_argument("source", type=Path, help="the C file to compile and run")
    parser.add_argument("--stdin-file", type=Path, help="file to feed to the program's stdin")
    parser.add_argument(
        "--sanitize",
        action="store_true",
        help="diagnostic build with AddressSanitizer and UBSan",
    )
    parser.add_argument(
        "--instructions", action="store_true", help="also count executed instructions"
    )
    parser.add_argument("--analyze", action="store_true", help="also print the source facts")
    parser.add_argument(
        "--arg", action="append", default=[], dest="args", help="program argument (repeatable)"
    )
    parser.add_argument("--image", default=SandboxSettings().image, help="sandbox image")
    return parser.parse_args(argv)


def build_job(options: argparse.Namespace) -> Job:
    source: Path = options.source
    stdin = options.stdin_file.read_bytes() if options.stdin_file else b""
    limits = Limits(memory_kb=SANITIZE_MEMORY_KB) if options.sanitize else Limits()
    return Job(
        files={source.name: source.read_text(encoding="utf-8")},
        analysis=Analysis(file=source.name) if options.analyze else None,
        build=Build(
            sources=[source.name],
            flags=list(SANITIZE_FLAGS if options.sanitize else DEFAULT_FLAGS),
        ),
        tests=[TestCase(id="1", stdin=stdin, args=options.args)],
        limits=limits,
        run_env=dict(SANITIZER_RUN_ENV) if options.sanitize else {},
        count_instructions=options.instructions,
    )


def _indent(text: str) -> str:
    return "".join(f"    {line}\n" for line in text.rstrip("\n").splitlines())


def _show_stream(name: str, data: bytes, truncated: bool) -> str:
    note = ", truncated" if truncated else ""
    header = f"  {name} ({len(data)} bytes{note})"
    if not data:
        return header + "\n"
    return f"{header}:\n{_indent(data.decode('utf-8', errors='replace'))}"


def _show_compile(compile_result: CompileResult) -> str:
    if compile_result.ok:
        state = "ok"
    elif compile_result.timed_out:
        state = "TIMED OUT"
    else:
        state = f"FAILED (exit code {compile_result.exit_code})"
    lines = f"compile: {state}, {compile_result.duration_ms:.0f} ms"
    if compile_result.binary_size is not None:
        lines += f", binary {compile_result.binary_size} bytes"
    lines += "\n"
    if compile_result.output:
        note = " (truncated)" if compile_result.output_truncated else ""
        lines += f"  diagnostics{note}:\n{_indent(compile_result.output)}"
    return lines


def _show_test(test: TestResult) -> str:
    if test.status is RunStatus.EXITED:
        outcome = f"exited with code {test.exit_code}"
    elif test.status is RunStatus.SIGNALED:
        outcome = f"killed by signal {test.signal}"
    else:
        outcome = test.status.value.replace("_", " ").upper()
    measures = (
        f"cpu {test.cpu_time_ms:.1f} ms, wall {test.wall_time_ms:.1f} ms, "
        f"max rss {test.max_rss_kb} KB"
    )
    if test.instructions is not None:
        measures += f", {test.instructions:,} instructions"
    return (
        f"test {test.id}: {outcome}\n  {measures}\n"
        + _show_stream("stdout", test.stdout, test.stdout_truncated)
        + _show_stream("stderr", test.stderr, test.stderr_truncated)
    )


def render(report: Report) -> str:
    parts: list[str] = []
    if report.error:
        parts.append(f"SUPERVISOR ERROR:\n{_indent(report.error)}")
    if report.analysis is not None:
        if report.analysis.ok and report.analysis.facts is not None:
            facts = report.analysis.facts
            parts.append(
                "analysis:\n"
                f"  includes: {', '.join(facts.includes) or '-'}\n"
                + "".join(f"  {name}: {lines}\n" for name, lines in facts.constructs.items())
                + "".join(f"  type {name}: {lines}\n" for name, lines in facts.types.items())
                + "".join(f"  call {name}: {lines}\n" for name, lines in facts.calls.items())
                + "".join(
                    f"  function {f.name} (line {f.line}) calls {f.calls}\n"
                    for f in facts.functions
                )
            )
        else:
            parts.append(f"analysis FAILED:\n{_indent(report.analysis.error)}")
    if report.compile is not None:
        parts.append(_show_compile(report.compile))
    parts.extend(_show_test(test) for test in report.tests)
    return "\n".join(parts)


async def _run(job: Job, image: str) -> Report:
    return await DockerSandbox(SandboxSettings(image=image)).run(job)


def main(argv: list[str] | None = None) -> int:
    options = _parse_args(argv)
    try:
        job = build_job(options)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    started = time.monotonic()
    try:
        report = asyncio.run(_run(job, options.image))
    except SandboxError as exc:
        print(f"sandbox error: {exc}", file=sys.stderr)
        return 1
    print(render(report), end="")
    print(f"\n(total {time.monotonic() - started:.2f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
