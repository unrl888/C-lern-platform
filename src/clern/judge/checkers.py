"""Comparison of a program's output with the expected output.

Four checkers, chosen per task with `CheckerSpec`:

- `exact`: byte for byte.
- `lines`: line by line, ignoring trailing whitespace on each line and trailing blank
  lines at the end.
- `tokens`: whitespace-separated tokens must be equal.
- `float`: tokens; a non-integer number in the expected output matches a finite number
  within `eps * max(1, |expected|)`; everything else must match exactly.

All checkers but `exact` treat `\\r\\n` as `\\n`. Output is decoded as UTF-8 with
replacement, so invalid bytes never raise. Whitespace means the ASCII set C's
`isspace` uses: space, `\\t`, `\\n`, `\\r`, `\\f`, `\\v`.

`check_output` returns structured data only; wording is the UI's job.
"""

import math
import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from clern.judge.verdicts import Verdict

FRAGMENT_LIMIT = 200
"""Fragments in a `Mismatch` are cut to this many characters."""

_WHITESPACE = " \t\n\r\f\v"
_TOKEN_SPLIT = re.compile(r"[ \t\n\r\f\v]+")
_BYTE_TOKEN_SPLIT = re.compile(rb"[ \t\n\r\f\v]+")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_CHUNK = 4096

CheckerType = Literal["exact", "lines", "tokens", "float"]
DEFAULT_EPS = 1e-6


class CheckerSpec(BaseModel):
    """How to compare outputs.

    In YAML either a bare name (`checker: tokens`) or a mapping
    (`checker: {type: float, eps: 1e-4}`). A non-default `eps` is only accepted for
    `float`, where it is used.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: CheckerType = "lines"
    eps: float = Field(default=DEFAULT_EPS, gt=0, lt=1)
    """Tolerance of the `float` checker, relative for |expected| > 1 and absolute below."""

    @model_validator(mode="before")
    @classmethod
    def _from_name(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"type": data}
        return data

    @model_validator(mode="after")
    def _eps_only_for_float(self) -> "CheckerSpec":
        # The default is tolerated so that a dumped spec validates again.
        if self.eps != DEFAULT_EPS and self.type != "float":
            raise ValueError("eps is only used by the float checker")
        return self


class CheckOutcome(StrEnum):
    OK = "ok"
    WRONG_ANSWER = "wrong_answer"
    PRESENTATION_ERROR = "presentation_error"
    """The configured checker failed, but the whitespace-separated tokens are equal."""


class MismatchUnit(StrEnum):
    BYTE = "byte"
    LINE = "line"
    TOKEN = "token"


class Mismatch(BaseModel):
    """The first place where the outputs differ, as seen by the configured checker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    unit: MismatchUnit
    index: int = Field(ge=1)
    """1-based number of the first differing byte, line or token."""
    expected: str | None
    """The expected fragment; None when the expected output ran out first."""
    actual: str | None
    """The actual fragment; None when the actual output ran out first."""
    expected_truncated: bool = False
    actual_truncated: bool = False


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: CheckOutcome
    mismatch: Mismatch | None = None
    """Set whenever the outcome is not OK."""

    @property
    def ok(self) -> bool:
        return self.outcome is CheckOutcome.OK

    @property
    def verdict(self) -> Verdict:
        return _VERDICTS[self.outcome]


_VERDICTS = {
    CheckOutcome.OK: Verdict.OK,
    CheckOutcome.WRONG_ANSWER: Verdict.WA,
    CheckOutcome.PRESENTATION_ERROR: Verdict.PE,
}


def check_output(spec: CheckerSpec, expected: bytes, actual: bytes) -> CheckResult:
    """Compare `actual` with `expected` using the checker described by `spec`."""
    if spec.type == "exact":
        mismatch = _compare_exact(expected, actual)
    else:
        expected_text = _decode(expected)
        actual_text = _decode(actual)
        if spec.type == "lines":
            mismatch = _compare_lines(expected_text, actual_text)
        elif spec.type == "tokens":
            mismatch = _compare_tokens(_tokens(expected_text), _tokens(actual_text), None)
        else:
            mismatch = _compare_tokens(_tokens(expected_text), _tokens(actual_text), spec.eps)

    if mismatch is None:
        return CheckResult(outcome=CheckOutcome.OK)
    # `tokens` and `float` fail only when the tokens differ, so they never give PE.
    if spec.type == "exact":
        same_tokens = _byte_tokens(expected) == _byte_tokens(actual)
    elif spec.type == "lines":
        same_tokens = _tokens(_decode(expected)) == _tokens(_decode(actual))
    else:
        same_tokens = False
    outcome = CheckOutcome.PRESENTATION_ERROR if same_tokens else CheckOutcome.WRONG_ANSWER
    return CheckResult(outcome=outcome, mismatch=mismatch)


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _tokens(text: str) -> list[str]:
    return [token for token in _TOKEN_SPLIT.split(text) if token]


def _byte_tokens(data: bytes) -> list[bytes]:
    # Byte-level, so that two different invalid sequences never compare equal.
    return [token for token in _BYTE_TOKEN_SPLIT.split(data) if token]


def _clip(text: str) -> tuple[str, bool]:
    if len(text) > FRAGMENT_LIMIT:
        return text[:FRAGMENT_LIMIT], True
    return text, False


def _mismatch(unit: MismatchUnit, index: int, expected: str | None, actual: str | None) -> Mismatch:
    expected_truncated = actual_truncated = False
    if expected is not None:
        expected, expected_truncated = _clip(expected)
    if actual is not None:
        actual, actual_truncated = _clip(actual)
    return Mismatch(
        unit=unit,
        index=index,
        expected=expected,
        actual=actual,
        expected_truncated=expected_truncated,
        actual_truncated=actual_truncated,
    )


def _common_prefix_length(a: bytes, b: bytes) -> int:
    limit = min(len(a), len(b))
    start = 0
    # Skip equal chunks quickly; outputs can be megabytes long.
    while start < limit and a[start : start + _CHUNK] == b[start : start + _CHUNK]:
        start += _CHUNK
    start = min(start, limit)
    for position in range(start, min(start + _CHUNK, limit)):
        if a[position] != b[position]:
            return position
    return limit


def _byte_fragment(data: bytes, start: int) -> str | None:
    """The rest of the line from `start` (newline included), or None at end of data."""
    if start >= len(data):
        return None
    end = data.find(b"\n", start)
    end = len(data) if end == -1 else end + 1
    # Decoding more than this cannot be needed for FRAGMENT_LIMIT + 1 characters.
    end = min(end, start + 4 * (FRAGMENT_LIMIT + 1))
    return data[start:end].decode("utf-8", errors="replace")


def _is_continuation(data: bytes, position: int) -> bool:
    return position < len(data) and data[position] & 0xC0 == 0x80


def _compare_exact(expected: bytes, actual: bytes) -> Mismatch | None:
    if expected == actual:
        return None
    position = _common_prefix_length(expected, actual)
    # Fragments start at a character boundary so a multi-byte character is shown whole.
    # Bytes before `position` are equal, so both sides share the same boundary.
    start = position
    while start > 0 and start > position - 3:
        if not (_is_continuation(expected, start) or _is_continuation(actual, start)):
            break
        start -= 1
    return _mismatch(
        MismatchUnit.BYTE,
        position + 1,
        _byte_fragment(expected, start),
        _byte_fragment(actual, start),
    )


def _lines(text: str) -> list[str]:
    lines = [line.rstrip(_WHITESPACE) for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _compare_lines(expected_text: str, actual_text: str) -> Mismatch | None:
    expected = _lines(expected_text)
    actual = _lines(actual_text)
    for index in range(max(len(expected), len(actual))):
        expected_line = expected[index] if index < len(expected) else None
        actual_line = actual[index] if index < len(actual) else None
        if expected_line != actual_line:
            return _mismatch(MismatchUnit.LINE, index + 1, expected_line, actual_line)
    return None


def _float_tokens_match(expected: str, actual: str, eps: float) -> bool:
    if expected == actual:
        return True
    if _INTEGER.fullmatch(expected) or not _NUMBER.fullmatch(expected):
        return False
    if not _NUMBER.fullmatch(actual):
        return False
    expected_value = float(expected)
    actual_value = float(actual)
    if not (math.isfinite(expected_value) and math.isfinite(actual_value)):
        return False
    return abs(actual_value - expected_value) <= eps * max(1.0, abs(expected_value))


def _compare_tokens(expected: list[str], actual: list[str], eps: float | None) -> Mismatch | None:
    for index in range(max(len(expected), len(actual))):
        expected_token = expected[index] if index < len(expected) else None
        actual_token = actual[index] if index < len(actual) else None
        if expected_token is None or actual_token is None:
            matched = False
        elif eps is None:
            matched = expected_token == actual_token
        else:
            matched = _float_tokens_match(expected_token, actual_token, eps)
        if not matched:
            return _mismatch(MismatchUnit.TOKEN, index + 1, expected_token, actual_token)
    return None
