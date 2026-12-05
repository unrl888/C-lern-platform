"""Parsing and validation of the incoming `Job` (mirrors `clern.sandbox.models.Job`).

The host builds jobs with pydantic, so a well-behaved host never sends anything
invalid. The checks here are still strict: unknown keys, wrong types and out-of-range
values are rejected, so that a drift between the two sides of the contract fails loudly
instead of being half-understood.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass, field

PROTOCOL_VERSION = 2
MAX_NAME_BYTES = 255


class JobError(Exception):
    """The job is malformed; reported as `Report.error`."""


@dataclass(frozen=True)
class Limits:
    cpu_time_ms: int = 1000
    wall_time_ms: int = 3000
    memory_kb: int = 65_536
    output_bytes: int = 65_536
    stack_kb: int = 8192
    file_size_kb: int = 16_384


@dataclass(frozen=True)
class Analysis:
    file: str
    flags: list[str] = field(default_factory=lambda: ["-std=c99"])


@dataclass(frozen=True)
class Build:
    sources: list[str]
    compiler: str = "gcc"
    flags: list[str] = field(default_factory=list)
    link_flags: list[str] = field(default_factory=lambda: ["-lm"])
    timeout_ms: int = 10_000


@dataclass(frozen=True)
class TestCase:
    __test__ = False  # not a pytest class

    id: str
    stdin: bytes = b""
    args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Job:
    files: dict[str, str]
    analysis: Analysis | None = None
    build: Build | None = None
    tests: list[TestCase] = field(default_factory=list)
    limits: Limits = field(default_factory=Limits)
    run_env: dict[str, str] = field(default_factory=dict)
    count_instructions: bool = False


# --------------------------------------------------------------------------------------
# Low-level readers
# --------------------------------------------------------------------------------------


class _Object:
    """A JSON object with type-checked accessors and a check for unknown keys."""

    def __init__(self, value: object, where: str, allowed: frozenset[str]) -> None:
        if not isinstance(value, dict):
            raise JobError(f"{where}: expected an object")
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise JobError(f"{where}: unknown field(s) {', '.join(unknown)}")
        self._value: dict[str, object] = value
        self._where = where

    def has(self, key: str) -> bool:
        return key in self._value and self._value[key] is not None

    def raw(self, key: str) -> object:
        return self._value.get(key)

    def get_int(self, key: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
        value = self._value.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise JobError(f"{self._where}.{key}: expected an integer")
        if value < minimum or (maximum is not None and value > maximum):
            bounds = f">= {minimum}" if maximum is None else f"in [{minimum}, {maximum}]"
            raise JobError(f"{self._where}.{key}: must be {bounds}")
        return value

    def get_bool(self, key: str, default: bool) -> bool:
        value = self._value.get(key, default)
        if not isinstance(value, bool):
            raise JobError(f"{self._where}.{key}: expected a boolean")
        return value

    def get_str(self, key: str, default: str | None = None) -> str:
        value = self._value.get(key, default)
        if not isinstance(value, str):
            raise JobError(f"{self._where}.{key}: expected a string")
        return _checked_text(value, f"{self._where}.{key}")

    def get_str_list(self, key: str, default: list[str]) -> list[str]:
        value = self._value.get(key, default)
        if not isinstance(value, list):
            raise JobError(f"{self._where}.{key}: expected a list of strings")
        result: list[str] = []
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise JobError(f"{self._where}.{key}[{index}]: expected a string")
            result.append(_checked_text(item, f"{self._where}.{key}[{index}]"))
        return result

    def get_str_map(self, key: str) -> dict[str, str]:
        value = self._value.get(key, {})
        if not isinstance(value, dict):
            raise JobError(f"{self._where}.{key}: expected an object of strings")
        result: dict[str, str] = {}
        for name, item in value.items():
            if not isinstance(item, str):
                raise JobError(f"{self._where}.{key}[{name!r}]: expected a string")
            result[_checked_text(name, f"{self._where}.{key}")] = item
        return result


def _checked_text(value: str, where: str) -> str:
    """Strings end up in argv, the environment or file names: no NUL, valid UTF-8."""
    if "\0" in value:
        raise JobError(f"{where}: contains a NUL character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise JobError(f"{where}: not valid UTF-8") from None
    return value


def _decode_base64(value: object, where: str) -> bytes:
    if not isinstance(value, str):
        raise JobError(f"{where}: expected a base64 string")
    # Pydantic writes the URL-safe alphabet with padding; accept both alphabets and
    # missing padding to be lenient about what is otherwise an unambiguous encoding.
    text = value.replace("+", "-").replace("/", "_")
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise JobError(f"{where}: invalid base64") from None


def check_file_name(name: str, where: str) -> str:
    """Only plain names: no directories, nothing hidden, nothing special."""
    if not name:
        raise JobError(f"{where}: empty file name")
    if "/" in name or "\0" in name or name.startswith("."):
        raise JobError(f"{where}: {name!r} is not a plain file name")
    if len(name.encode("utf-8", errors="surrogatepass")) > MAX_NAME_BYTES:
        raise JobError(f"{where}: file name is too long")
    return name


# --------------------------------------------------------------------------------------
# The job
# --------------------------------------------------------------------------------------


def _parse_limits(value: object) -> Limits:
    if value is None:
        return Limits()
    obj = _Object(
        value,
        "limits",
        frozenset(
            {
                "cpu_time_ms",
                "wall_time_ms",
                "memory_kb",
                "output_bytes",
                "stack_kb",
                "file_size_kb",
            }
        ),
    )
    defaults = Limits()
    return Limits(
        cpu_time_ms=obj.get_int("cpu_time_ms", defaults.cpu_time_ms, minimum=1, maximum=60_000),
        wall_time_ms=obj.get_int("wall_time_ms", defaults.wall_time_ms, minimum=1, maximum=120_000),
        memory_kb=obj.get_int("memory_kb", defaults.memory_kb, minimum=1),
        output_bytes=obj.get_int(
            "output_bytes", defaults.output_bytes, minimum=1, maximum=8 * 1024 * 1024
        ),
        stack_kb=obj.get_int("stack_kb", defaults.stack_kb, minimum=1),
        file_size_kb=obj.get_int("file_size_kb", defaults.file_size_kb, minimum=1),
    )


def _parse_analysis(value: object, files: Mapping[str, str]) -> Analysis:
    obj = _Object(value, "analysis", frozenset({"file", "flags"}))
    name = obj.get_str("file")
    if name not in files:
        raise JobError(f"analysis.file: {name!r} is not one of the job's files")
    return Analysis(file=name, flags=obj.get_str_list("flags", ["-std=c99"]))


def _parse_build(value: object, files: Mapping[str, str]) -> Build:
    obj = _Object(
        value, "build", frozenset({"compiler", "sources", "flags", "link_flags", "timeout_ms"})
    )
    compiler = obj.get_str("compiler", "gcc")
    if compiler not in ("gcc", "clang"):
        raise JobError("build.compiler: must be 'gcc' or 'clang'")
    sources = obj.get_str_list("sources", [])
    if not sources:
        raise JobError("build.sources: at least one source is required")
    for index, source in enumerate(sources):
        if source not in files:
            raise JobError(f"build.sources[{index}]: {source!r} is not one of the job's files")
    return Build(
        compiler=compiler,
        sources=sources,
        flags=obj.get_str_list("flags", []),
        link_flags=obj.get_str_list("link_flags", ["-lm"]),
        timeout_ms=obj.get_int("timeout_ms", 10_000, minimum=1, maximum=60_000),
    )


def _parse_test(value: object, index: int) -> TestCase:
    where = f"tests[{index}]"
    obj = _Object(value, where, frozenset({"id", "stdin", "args"}))
    stdin = _decode_base64(obj.raw("stdin"), f"{where}.stdin") if obj.has("stdin") else b""
    return TestCase(id=obj.get_str("id"), stdin=stdin, args=obj.get_str_list("args", []))


def parse_job(value: object) -> Job:
    obj = _Object(
        value,
        "job",
        frozenset(
            {
                "version",
                "files",
                "analysis",
                "build",
                "tests",
                "limits",
                "run_env",
                "count_instructions",
            }
        ),
    )
    version = obj.get_int("version", PROTOCOL_VERSION, minimum=0)
    if version != PROTOCOL_VERSION:
        raise JobError(f"unsupported protocol version {version} (expected {PROTOCOL_VERSION})")

    files = obj.get_str_map("files")
    if not files:
        raise JobError("files: at least one file is required")
    for name, text in files.items():
        check_file_name(name, "files")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise JobError(f"files[{name!r}]: not valid UTF-8") from None

    run_env = obj.get_str_map("run_env")
    for key in run_env:
        if not key or "=" in key:
            raise JobError(f"run_env: invalid variable name {key!r}")
    for key, item in run_env.items():
        _checked_text(item, f"run_env[{key!r}]")

    raw_tests = obj.raw("tests")
    if raw_tests is None:
        raw_tests = []
    if not isinstance(raw_tests, list):
        raise JobError("tests: expected a list")

    return Job(
        files=files,
        analysis=_parse_analysis(obj.raw("analysis"), files) if obj.has("analysis") else None,
        build=_parse_build(obj.raw("build"), files) if obj.has("build") else None,
        tests=[_parse_test(item, index) for index, item in enumerate(raw_tests)],
        limits=_parse_limits(obj.raw("limits")),
        run_env=run_env,
        count_instructions=obj.get_bool("count_instructions", False),
    )
