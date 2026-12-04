"""Reading AddressSanitizer, LeakSanitizer and UBSan reports from a sanitized run.

A finding is recognised only when both hold:

* the program exited with `SANITIZER_EXIT_CODE`, which the sanitizer runtime uses when it
  stops a program (`clern.sandbox.presets.SANITIZER_RUN_ENV` sets it for all three tools);
* stderr contains a report headline: `==PID==ERROR: AddressSanitizer: ...`,
  `==PID==ERROR: LeakSanitizer: ...` or `<location>: runtime error: ...`.

A program that prints something report-like but exits with another code, or exits with
that code without a report, is not a finding. When stderr has several headlines the last
one is taken: the runtime prints its report just before the process ends, after anything
the program wrote itself.

The formats are those of gcc 14's libsanitizer as captured in `tests/judge/pipeline/
fixtures/sanitizers/`. The kind comes from the report's `SUMMARY:` line (UBSan prints the
check name there thanks to `report_error_type=1`), with the headline as a fallback.
"""

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from clern.judge.result import SanitizerFinding, SanitizerKind
from clern.sandbox.models import RunStatus, TestResult
from clern.sandbox.presets import SANITIZER_EXIT_CODE

REPORT_LIMIT = 8192
"""`SanitizerFinding.report` is cut to this many characters."""

CRASH_KINDS: frozenset[SanitizerKind] = frozenset(
    {
        SanitizerKind.NULL_DEREFERENCE,
        SanitizerKind.SEGFAULT,
        SanitizerKind.STACK_OVERFLOW,
        SanitizerKind.DIVISION_BY_ZERO,
    }
)
"""Kinds that are ordinary crashes: the verdict is `RE` (with the finding attached), not
`SAN`."""

ASAN_KINDS: Mapping[str, SanitizerKind] = MappingProxyType(
    {
        "heap-buffer-overflow": SanitizerKind.HEAP_BUFFER_OVERFLOW,
        "stack-buffer-overflow": SanitizerKind.STACK_BUFFER_OVERFLOW,
        "stack-buffer-underflow": SanitizerKind.STACK_BUFFER_OVERFLOW,
        "dynamic-stack-buffer-overflow": SanitizerKind.STACK_BUFFER_OVERFLOW,
        "global-buffer-overflow": SanitizerKind.GLOBAL_BUFFER_OVERFLOW,
        "heap-use-after-free": SanitizerKind.USE_AFTER_FREE,
        "stack-use-after-scope": SanitizerKind.USE_AFTER_SCOPE,
        "stack-use-after-return": SanitizerKind.USE_AFTER_SCOPE,
        "double-free": SanitizerKind.DOUBLE_FREE,
        "bad-free": SanitizerKind.BAD_FREE,
        "alloc-dealloc-mismatch": SanitizerKind.BAD_FREE,
        "SEGV": SanitizerKind.SEGFAULT,
        "BUS": SanitizerKind.SEGFAULT,
        "stack-overflow": SanitizerKind.STACK_OVERFLOW,
        "FPE": SanitizerKind.DIVISION_BY_ZERO,
    }
)
"""AddressSanitizer error type (first word of its `SUMMARY:`) -> kind; others are OTHER."""

UBSAN_KINDS: Mapping[str, SanitizerKind] = MappingProxyType(
    {
        "signed-integer-overflow": SanitizerKind.INTEGER_OVERFLOW,
        "unsigned-integer-overflow": SanitizerKind.INTEGER_OVERFLOW,
        "integer-divide-by-zero": SanitizerKind.DIVISION_BY_ZERO,
        "float-divide-by-zero": SanitizerKind.DIVISION_BY_ZERO,
        "invalid-shift-base": SanitizerKind.INVALID_SHIFT,
        "invalid-shift-exponent": SanitizerKind.INVALID_SHIFT,
        "shift-base": SanitizerKind.INVALID_SHIFT,
        "shift-exponent": SanitizerKind.INVALID_SHIFT,
        "out-of-bounds-index": SanitizerKind.INDEX_OUT_OF_BOUNDS,
        "null-pointer-use": SanitizerKind.NULL_DEREFERENCE,
        "invalid-null-argument": SanitizerKind.NULL_DEREFERENCE,
        "nullptr-with-offset": SanitizerKind.NULL_DEREFERENCE,
        "nullptr-with-nonzero-offset": SanitizerKind.NULL_DEREFERENCE,
        "nullptr-after-nonzero-offset": SanitizerKind.NULL_DEREFERENCE,
    }
)
"""UBSan check name (from its `SUMMARY:`) -> kind; others are OTHER."""

_UBSAN_MESSAGE_KINDS: tuple[tuple[re.Pattern[str], SanitizerKind], ...] = (
    (
        re.compile(r"^signed integer overflow:|^(negation|division) of .* cannot be represented"),
        SanitizerKind.INTEGER_OVERFLOW,
    ),
    (re.compile(r"^division by zero"), SanitizerKind.DIVISION_BY_ZERO),
    (re.compile(r"^(shift exponent|left shift of)"), SanitizerKind.INVALID_SHIFT),
    (re.compile(r"^index .* out of bounds for type"), SanitizerKind.INDEX_OUT_OF_BOUNDS),
    (
        re.compile(r"null pointer( of type| passed as argument)|offset .* to null pointer"),
        SanitizerKind.NULL_DEREFERENCE,
    ),
)
"""Fallback when the UBSan summary is missing: the headline's wording."""

_ASAN_HEADLINE = re.compile(
    r"^==\d+==ERROR: (?P<tool>AddressSanitizer|LeakSanitizer): (?P<message>.*)$", re.MULTILINE
)
_UBSAN_HEADLINE = re.compile(
    r"^(?P<where>[^\n]*?): runtime error: (?P<message>[^\n]*)$", re.MULTILINE
)
_ASAN_SUMMARY = re.compile(r"^SUMMARY: AddressSanitizer: (?P<type>\S+)", re.MULTILINE)
_UBSAN_SUMMARY = re.compile(r"^SUMMARY: UndefinedBehaviorSanitizer: (?P<type>\S+)", re.MULTILINE)
_LEAK_HEADER = re.compile(r"^(?P<text>(?:Direct|Indirect) leak of .*?)(?: allocated from:)?$")
_FRAME = re.compile(
    r"^\s*#(?P<index>\d+) 0x[0-9a-fA-F]+ in (?P<function>\S+) "
    r"(?P<path>[^\s()][^\n]*?):(?P<line>\d+)(?::\d+)?\s*$"
)
_ANY_FRAME = re.compile(r"^\s*#\d+ ")
_UBSAN_LOCATION = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::\d+)?$")
_REGISTERS = re.compile(
    r"(?: at pc 0x[0-9a-fA-F]+ bp 0x[0-9a-fA-F]+ sp 0x[0-9a-fA-F]+"
    r"| \(pc 0x[0-9a-fA-F]+ bp 0x[0-9a-fA-F]+ sp 0x[0-9a-fA-F]+ T\d+\))"
)
_ZERO_PAGE = re.compile(r"^==\d+==Hint: address points to the zero page\.$", re.MULTILINE)


@dataclass(frozen=True)
class Frame:
    index: int
    function: str
    path: str
    line: int


def _job_file(path: str, files: Collection[str]) -> str | None:
    """The job file a source path refers to, or None for library and system code.

    Sources are compiled from the sandbox's source directory, so a frame names a job file
    by its absolute path there (`/work/src/solution.c`) and UBSan by the name as given to
    the compiler (`solution.c`). Job files are plain names, so the last component decides.
    """
    name = path.rsplit("/", 1)[-1]
    return name if name in files else None


def _frames(lines: list[str]) -> list[Frame]:
    """The first stack trace in `lines`: from its `#0` frame to the first non-frame line."""
    frames: list[Frame] = []
    started = False
    for line in lines:
        if _ANY_FRAME.match(line):
            started = True
            match = _FRAME.match(line)
            if match is not None:
                frames.append(
                    Frame(
                        int(match["index"]),
                        match["function"],
                        match["path"],
                        int(match["line"]),
                    )
                )
        elif started:
            break
    return frames


def _preamble(lines: list[str]) -> str:
    """The report lines before its first stack frame (access type, hints)."""
    head: list[str] = []
    for line in lines:
        if _ANY_FRAME.match(line):
            break
        head.append(line)
    return "\n".join(head)


def _innermost_job_frame(frames: list[Frame], files: Collection[str]) -> tuple[str, Frame] | None:
    for frame in frames:
        name = _job_file(frame.path, files)
        if name is not None:
            return name, frame
    return None


def _clip(text: str) -> str:
    if len(text) <= REPORT_LIMIT:
        return text
    return text[:REPORT_LIMIT]


def _asan_finding(match: re.Match[str], text: str, files: Collection[str]) -> SanitizerFinding:
    rest = text[match.end() :]
    report_lines = rest.splitlines()
    message = _REGISTERS.sub("", match["message"]).strip()
    if message.endswith(":"):
        message = message[:-1].rstrip()
    message = message.removesuffix(" in thread T0")

    if match["tool"] == "LeakSanitizer":
        kind = SanitizerKind.MEMORY_LEAK
        for line in report_lines:
            leak = _LEAK_HEADER.match(line)
            if leak is not None:
                message = leak["text"]
                break
    else:
        summary = _ASAN_SUMMARY.search(rest)
        if summary is not None:
            error_type = summary["type"]
        else:
            error_type = message.split(" ", 1)[0]
            if message.startswith("attempting double-free"):
                error_type = "double-free"
            elif message.startswith("attempting free on address which was not malloc()-ed"):
                error_type = "bad-free"
        kind = ASAN_KINDS.get(error_type, SanitizerKind.OTHER)
        if kind is SanitizerKind.SEGFAULT and _ZERO_PAGE.search(_preamble(report_lines)):
            kind = SanitizerKind.NULL_DEREFERENCE

    located = _innermost_job_frame(_frames(report_lines), files)
    return SanitizerFinding(
        kind=kind,
        message=message,
        file=located[0] if located else None,
        line=located[1].line if located else None,
        function=located[1].function if located else None,
        report=_clip(text[match.start() :]),
    )


def _ubsan_kind(message: str, rest: str) -> SanitizerKind:
    summary = _UBSAN_SUMMARY.search(rest)
    if summary is not None and summary["type"] in UBSAN_KINDS:
        return UBSAN_KINDS[summary["type"]]
    for pattern, kind in _UBSAN_MESSAGE_KINDS:
        if pattern.search(message):
            return kind
    return SanitizerKind.OTHER


def _ubsan_finding(match: re.Match[str], text: str, files: Collection[str]) -> SanitizerFinding:
    rest = text[match.end() :]
    message = match["message"].strip()
    frames = _frames(rest.splitlines())
    located = _innermost_job_frame(frames, files)

    file: str | None = None
    line: int | None = None
    function: str | None = None
    where = _UBSAN_LOCATION.match(match["where"])
    if where is not None and (name := _job_file(where["path"], files)) is not None:
        file, line = name, int(where["line"])
        # The function is that of the frame at the same place, normally frame #0.
        for frame in frames:
            if _job_file(frame.path, files) == name and frame.line == line:
                function = frame.function
                break
    elif located is not None:
        file, line, function = located[0], located[1].line, located[1].function

    return SanitizerFinding(
        kind=_ubsan_kind(message, rest),
        message=message,
        file=file,
        line=line,
        function=function,
        report=_clip(text[match.start() :]),
    )


def parse_sanitizer_report(stderr: bytes, files: Collection[str]) -> SanitizerFinding | None:
    """The finding described by the last sanitizer report in `stderr`, if there is one.

    `files` are the job's file names; the finding's location is the innermost stack frame
    in one of them. This looks at the text only: use `sanitizer_finding` for a test run.
    """
    text = stderr.decode("utf-8", errors="replace")
    asan = list(_ASAN_HEADLINE.finditer(text))
    ubsan = list(_UBSAN_HEADLINE.finditer(text))
    last_asan = asan[-1] if asan else None
    last_ubsan = ubsan[-1] if ubsan else None
    if last_asan is None and last_ubsan is None:
        return None
    if last_ubsan is None or (last_asan is not None and last_asan.start() > last_ubsan.start()):
        assert last_asan is not None
        return _asan_finding(last_asan, text, files)
    return _ubsan_finding(last_ubsan, text, files)


def sanitizer_finding(result: TestResult, files: Collection[str]) -> SanitizerFinding | None:
    """The sanitizer finding of one run of a sanitized build, or None.

    Requires the sanitizers' exit code and a report on stderr (see the module docstring).
    """
    if result.status is not RunStatus.EXITED or result.exit_code != SANITIZER_EXIT_CODE:
        return None
    return parse_sanitizer_report(result.stderr, files)


def is_crash(kind: SanitizerKind) -> bool:
    """True for kinds judged `RE` rather than `SAN`."""
    return kind in CRASH_KINDS
