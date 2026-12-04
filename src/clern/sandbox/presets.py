"""Compiler flags and sanitizer settings for building jobs.

The language standard is a parameter (`Course.std_flag`, e.g. `-std=c99`): nothing in the
judge hard-codes it. `DEFAULT_FLAGS` and `SANITIZE_FLAGS` are the C99 instances kept for
the sandbox's manual tool and its tests.
"""

from typing import Final

DEFAULT_STD_FLAG: Final = "-std=c99"

WARNING_FLAGS: Final[tuple[str, ...]] = ("-Wall", "-Wextra", "-pedantic")

MEASURED_FLAGS: Final[tuple[str, ...]] = (*WARNING_FLAGS, "-O2")
"""The measured (release) build, after the standard flag."""

SANITIZE_ONLY_FLAGS: Final[tuple[str, ...]] = (
    *WARNING_FLAGS,
    "-O0",
    "-g",
    "-fsanitize=address,undefined",
    "-fno-sanitize-recover=all",
    "-fno-omit-frame-pointer",
)
"""The diagnostic (debug) build, after the standard flag: AddressSanitizer (with
LeakSanitizer) and UBSan, every finding fatal."""

ANALYSIS_DEFINES: Final[tuple[str, ...]] = ("-D__NO_CTYPE",)
"""Extra flags for clang's source analysis.

glibc's <ctype.h> defines `isdigit`, `isalpha`, ... (all twelve `is*` classifiers) as
macros that expand to a table lookup, so without this they never show up in
`SourceFacts.calls`. With `__NO_CTYPE` the header declares them as plain functions.
`toupper`, `tolower`, `getc`, `putc`, `getchar` and `putchar` are already calls in an
unoptimised parse. C99 requires `isnan`, `isinf`, `isfinite`, `signbit`, `fpclassify`
and `assert` to be macros; no switch turns them into calls."""


def measured_flags(std_flag: str) -> list[str]:
    return [std_flag, *MEASURED_FLAGS]


def sanitize_flags(std_flag: str) -> list[str]:
    return [std_flag, *SANITIZE_ONLY_FLAGS]


def analysis_flags(std_flag: str) -> list[str]:
    return [std_flag, *ANALYSIS_DEFINES]


DEFAULT_FLAGS: Final[tuple[str, ...]] = (DEFAULT_STD_FLAG, *MEASURED_FLAGS)
"""The measured build for C99."""

SANITIZE_FLAGS: Final[tuple[str, ...]] = (DEFAULT_STD_FLAG, *SANITIZE_ONLY_FLAGS)
"""The diagnostic build for C99."""

SANITIZER_EXIT_CODE: Final = 86
"""Exit code of a sanitized program that a sanitizer stopped.

AddressSanitizer, LeakSanitizer and UBSan share one runtime here, but the exit code of
each is taken from a different options variable (measured with gcc 14: ASan and LSan
reports exit with LSAN_OPTIONS' `exitcode`, UBSan reports with UBSAN_OPTIONS'), so it is
set in all three. A finding is recognised by this code *and* a report on stderr."""

_ASAN_OPTIONS: Final = ":".join(
    (
        f"exitcode={SANITIZER_EXIT_CODE}",
        "abort_on_error=0",
        "halt_on_error=1",
        "detect_leaks=1",
        "leak_check_at_exit=1",
        # malloc returns NULL for impossible sizes, as without sanitizers, instead of a
        # fatal allocation-size-too-big report.
        "allocator_may_return_null=1",
        # Freed memory stays poisoned (and resident) in the quarantine; the default of
        # 256 MB would make malloc-heavy programs look hungry in the debug phase.
        "quarantine_size_mb=32",
        "detect_stack_use_after_return=0",
        "handle_segv=1",
        "handle_sigbus=1",
        "handle_sigfpe=1",
        "handle_abort=0",
        "print_summary=1",
        "color=never",
        "log_path=stderr",
    )
)
_UBSAN_OPTIONS: Final = ":".join(
    (
        f"exitcode={SANITIZER_EXIT_CODE}",
        "halt_on_error=1",
        "print_stacktrace=1",
        "print_summary=1",
        # The summary names the check (`signed-integer-overflow`, ...) instead of a
        # generic `undefined-behavior`.
        "report_error_type=1",
        "color=never",
        "log_path=stderr",
    )
)
_LSAN_OPTIONS: Final = ":".join(
    (f"exitcode={SANITIZER_EXIT_CODE}", "detect_leaks=1", "max_leaks=20", "log_path=stderr")
)

SANITIZER_RUN_ENV: Final[dict[str, str]] = {
    "ASAN_OPTIONS": _ASAN_OPTIONS,
    "UBSAN_OPTIONS": _UBSAN_OPTIONS,
    "LSAN_OPTIONS": _LSAN_OPTIONS,
}
"""`Job.run_env` for sanitized builds. Every option that matters is spelled out, which
also overrides `__asan_default_options` and friends defined by the program itself.

When LeakSanitizer reports a leak it exits with `_exit`, so output still sitting in stdio
buffers is lost: a verdict for a leak must not depend on stdout."""

SANITIZE_MEMORY_KB: Final = 256 * 1024
"""A memory limit that leaves room for AddressSanitizer's shadow memory and quarantine
(used by the sandbox's manual tool; the judge computes its own)."""
