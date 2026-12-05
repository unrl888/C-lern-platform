"""Constrained string types shared by the content models.

Every string field rejects YAML scalars that were parsed as something else (numbers,
booleans, dates) with a hint to quote them, instead of silently converting `010` to `8`
or `no` to `False`.
"""

import re
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator
from pydantic_core import PydanticCustomError

from clern.judge.rules import HEADER_RE, IDENTIFIER_RE, type_name_problem

SLUG_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
CONCEPT_RE = re.compile(r"\w+(?:-\w+)*")
URL_RE = re.compile(r"https?://\S+")
TITLE_MAX = 200


def _require_str(value: Any) -> Any:
    if isinstance(value, bool):
        raise PydanticCustomError(
            "yaml_string",
            "expected a string, got the boolean {value}: YAML reads yes/no/on/off/true/false"
            " as booleans, quote the value",
            {"value": str(value).lower()},
        )
    if isinstance(value, int | float):
        raise PydanticCustomError(
            "yaml_string",
            "expected a string, got the number {value}: quote the value in YAML",
            {"value": value},
        )
    if value is not None and not isinstance(value, str):
        raise PydanticCustomError(
            "yaml_string",
            "expected a string, got {kind}: quote the value in YAML",
            {"kind": type(value).__name__},
        )
    return value


def _line(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    if "\n" in value or "\r" in value:
        raise ValueError("must be a single line")
    if value != value.strip():
        raise ValueError("must not start or end with whitespace")
    if len(value) > TITLE_MAX:
        raise ValueError(f"must be at most {TITLE_MAX} characters")
    return value


def _block(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


def _pattern(regex: re.Pattern[str], what: str) -> AfterValidator:
    def check(value: str) -> str:
        if not regex.fullmatch(value):
            raise ValueError(f"{value!r} is not {what}")
        return value

    return AfterValidator(check)


def _concept(value: str) -> str:
    if value != value.lower() or not CONCEPT_RE.fullmatch(value):
        raise ValueError(
            f"{value!r} is not a concept tag: lowercase words joined by '-', e.g. 'for-loop'"
        )
    return value


def _type_name(value: str) -> str:
    if not IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{value!r} is not a type name such as 'double' or 'long_long'")
    if problem := type_name_problem(value):
        raise ValueError(f"{value!r} is not a type name: {problem}")
    return value


Str = Annotated[str, BeforeValidator(_require_str)]
"""Any string, but not a YAML number or boolean in disguise."""

Line = Annotated[Str, AfterValidator(_line)]
"""Non-empty single line without surrounding whitespace (titles, option texts)."""

Block = Annotated[Str, AfterValidator(_block)]
"""Non-empty text, may span lines (Markdown)."""

Slug = Annotated[
    Str, _pattern(SLUG_RE, "a valid id: lowercase letters and digits joined by - or _")
]
"""Lesson and task ids."""

ConceptTag = Annotated[Str, AfterValidator(_concept)]

HeaderName = Annotated[Str, _pattern(HEADER_RE, "a header name such as 'stdio.h'")]

CIdentifier = Annotated[Str, _pattern(IDENTIFIER_RE, "a C identifier")]

TypeName = Annotated[Str, AfterValidator(_type_name)]
"""A type as `SourceFacts.types` names it: `double`, `long_long`, `size_t`."""

Url = Annotated[Str, _pattern(URL_RE, "an http(s) URL")]
