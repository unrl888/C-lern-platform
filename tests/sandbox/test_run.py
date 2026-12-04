"""Normal behaviour: compiling and running well-behaved programs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.sandbox.models import Analysis, Job, RunStatus, TestCase

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker


async def test_hello_world(c: CRunner) -> None:
    report = await c.run(c.job("hello.c", tests=[TestCase(id="t")]))
    assert report.analysis is None
    assert report.compile is not None
    assert report.compile.ok
    assert report.compile.exit_code == 0
    assert not report.compile.timed_out
    assert report.compile.binary_size is not None
    assert report.compile.binary_size > 0
    [result] = report.tests
    assert result.id == "t"
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    assert result.signal is None
    assert result.stdout == b"Hello, world!\n"
    assert result.stderr == b""
    assert not result.stdout_truncated
    assert not result.stderr_truncated
    assert result.instructions is None
    assert 0 <= result.cpu_time_ms < 1000
    assert 0 < result.wall_time_ms < 3000
    # The program's own peak RSS, not inflated by the supervisor's (a few MiB at most).
    assert 0 < result.max_rss_kb < 8 * 1024


async def test_stdin_is_passed_byte_for_byte(c: CRunner) -> None:
    data = bytes(range(256)) + b"\x00\xff\xfe not utf-8 \xc3\x28 end\x00"
    report = await c.run(c.job("echo.c", tests=[TestCase(id="t", stdin=data)]))
    [result] = report.tests
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    assert result.stdout == data


async def test_large_stdin(c: CRunner) -> None:
    data = b"0123456789abcdef" * 65_536  # 1 MiB, more than a pipe buffer
    report = await c.run(
        c.job(
            "echo.c",
            tests=[TestCase(id="t", stdin=data)],
            limits=c.job("echo.c").limits.model_copy(update={"output_bytes": 2 * len(data)}),
        )
    )
    [result] = report.tests
    assert result.status is RunStatus.EXITED
    assert result.stdout == data


async def test_exit_codes_and_stderr(c: CRunner) -> None:
    tests = [TestCase(id=str(code), args=[str(code)]) for code in (0, 1, 42, 255)]
    report = await c.run(c.job("exit_code.c", tests=tests))
    for code, result in zip((0, 1, 42, 255), report.tests, strict=True):
        assert result.status is RunStatus.EXITED
        assert result.exit_code == code
        assert result.stderr == f"exiting with {code}\n".encode()


async def test_args(c: CRunner) -> None:
    args = ["one", "two words", "", "--flag", "üñí"]
    report = await c.run(c.job("args.c", tests=[TestCase(id="t", args=args)]))
    [result] = report.tests
    expected = "argc=6\n[./program]\n" + "".join(f"[{arg}]\n" for arg in args)
    assert result.stdout.decode() == expected


async def test_compile_error(c: CRunner) -> None:
    report = await c.run(c.job("compile_error.c", tests=[TestCase(id="t")]))
    assert report.compile is not None
    assert not report.compile.ok
    assert report.compile.exit_code not in (0, None)
    assert report.compile.binary_size is None
    assert "error" in report.compile.output
    assert "compile_error.c:4" in report.compile.output or "compile_error.c:5" in (
        report.compile.output
    )
    assert "undefined_name" in report.compile.output
    assert report.tests == []


async def test_warnings_do_not_fail_the_build(c: CRunner) -> None:
    report = await c.run(c.job("warning.c", tests=[TestCase(id="t")]))
    assert report.compile is not None
    assert report.compile.ok
    assert "unused_variable" in report.compile.output
    assert "-Wunused-variable" in report.compile.output
    [result] = report.tests
    assert result.stdout == b"still compiles\n"


async def test_multi_file_build(c: CRunner) -> None:
    job = c.job(
        "multi_main.c",
        "multi_util.c",
        extra_files=["multi_util.h"],
        tests=[TestCase(id="t")],
    )
    report = await c.run(job)
    assert report.compile is not None
    assert report.compile.ok, report.compile
    assert report.tests[0].stdout == b"42\n"


async def test_analysis_only_job(c: CRunner) -> None:
    job = Job(files={"hello.c": c.source("hello.c")}, analysis=Analysis(file="hello.c"))
    report = await c.run(job)
    assert report.compile is None
    assert report.tests == []
    assert report.analysis is not None
    assert report.analysis.ok
    assert report.analysis.facts is not None
    assert report.analysis.facts.calls == {"printf": [4]}


async def test_analysis_and_build_in_one_job(c: CRunner) -> None:
    job = c.job("hello.c", tests=[TestCase(id="t")]).model_copy(
        update={"analysis": Analysis(file="hello.c")}
    )
    report = await c.run(job)
    assert report.analysis is not None
    assert report.analysis.ok
    assert report.compile is not None
    assert report.compile.ok
    assert report.tests[0].stdout == b"Hello, world!\n"


async def test_tests_run_independently_and_in_order(c: CRunner) -> None:
    inputs = {"a": b"1 2 3", "b": b"", "c": b"-5 5 10", "d": b"1000000000 1000000000"}
    tests = [TestCase(id=name, stdin=data) for name, data in inputs.items()]
    report = await c.run(c.job("read_ints.c", tests=tests))
    assert [result.id for result in report.tests] == ["a", "b", "c", "d"]
    assert [result.stdout for result in report.tests] == [b"6\n", b"0\n", b"10\n", b"2000000000\n"]


async def test_clang_as_compiler(c: CRunner) -> None:
    job = c.job("hello.c", tests=[TestCase(id="t")])
    assert job.build is not None
    job = job.model_copy(update={"build": job.build.model_copy(update={"compiler": "clang"})})
    report = await c.run(job)
    assert report.compile is not None
    assert report.compile.ok, report.compile.output
    assert report.tests[0].stdout == b"Hello, world!\n"
