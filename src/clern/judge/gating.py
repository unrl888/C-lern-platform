"""Concept gating: a task may only need what its lesson and the earlier ones introduced.

Checked against the `SourceFacts` of the task's *reference* source, so that a task in
lesson 3 cannot need recursion that is only taught in lesson 5.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from clern.judge.rules import GROUPS, ItemKind, parse_rule_item, recursive_functions
from clern.sandbox.models import SourceFacts, is_known_construct

ALWAYS_ALLOWED: frozenset[str] = frozenset(
    {"function_def", "string_literal", "op:=", "op:+", "op:-", "op:*", "op:/", "op:neg", "op:pos"}
)
"""Constructs no C program can avoid; never gated. Everything else is."""

ALWAYS_ALLOWED_TYPES: frozenset[str] = frozenset({"int", "void"})
"""`int` is the type of `main`. `void` only comes with a function of the file, a pointer
or a cast, which are gated as constructs (`main(void)` does not name the type at all)."""

GATEABLE_KINDS: frozenset[ItemKind] = frozenset(
    {ItemKind.CONSTRUCT, ItemKind.GROUP, ItemKind.DERIVED}
)
"""Rule-item kinds that may appear in `Allowed.items` (headers and functions have their
own sets)."""


@dataclass(frozen=True)
class Allowed:
    """What a task may use: the union of `introduces` of its lesson and all earlier ones."""

    items: frozenset[str] = field(default=frozenset())
    """Rule items: constructs, groups, `recursion`, `user_function`."""
    headers: frozenset[str] = field(default=frozenset())
    functions: frozenset[str] = field(default=frozenset())
    """Library functions that may be referenced."""
    types: frozenset[str] = field(default=frozenset())
    """Type names as in `SourceFacts.types`: built-in types and typedefs of headers."""

    def __post_init__(self) -> None:
        for item in self.items:
            if parse_rule_item(item).kind not in GATEABLE_KINDS:
                raise ValueError(
                    f"{item!r} cannot be allowed as an item; use headers, functions or types"
                )
        for name in self.types:
            parse_rule_item(f"type:{name}")

    @classmethod
    def build(
        cls,
        items: Iterable[str] = (),
        headers: Iterable[str] = (),
        functions: Iterable[str] = (),
        types: Iterable[str] = (),
    ) -> "Allowed":
        return cls(frozenset(items), frozenset(headers), frozenset(functions), frozenset(types))

    def __or__(self, other: "Allowed") -> "Allowed":
        return Allowed(
            self.items | other.items,
            self.headers | other.headers,
            self.functions | other.functions,
            self.types | other.types,
        )

    def allows_type(self, name: str) -> bool:
        return name in ALWAYS_ALLOWED_TYPES or name in self.types

    def allows_construct(self, construct: str) -> bool:
        if construct in ALWAYS_ALLOWED or construct in self.items:
            return True
        return any(construct in GROUPS[group] for group in self.items if group in GROUPS)

    def allows_requirement(self, item: str) -> bool:
        """Whether a task in this context may *require* the rule item `item`.

        A group is satisfiable when any of its members is allowed; `call:f` when `f` is an
        allowed library function or user functions are allowed; `function:f` when user
        functions are allowed (or `f` is `main`); `type:t` when `t` is an allowed type.
        """
        parsed = parse_rule_item(item)
        match parsed.kind:
            case ItemKind.CONSTRUCT:
                return self.allows_construct(item)
            case ItemKind.GROUP:
                return item in self.items or any(map(self.allows_construct, GROUPS[item]))
            case ItemKind.DERIVED:
                return item in self.items
            case ItemKind.CALL:
                return parsed.name in self.functions or "user_function" in self.items
            case ItemKind.INCLUDE:
                return parsed.name in self.headers
            case ItemKind.FUNCTION:
                return parsed.name == "main" or "user_function" in self.items
            case ItemKind.TYPE:
                return self.allows_type(parsed.name)


class GatingKind(StrEnum):
    ITEM = "item"
    """A construct, `recursion` or `user_function`: `name` is the rule item."""
    TYPE = "type"
    """A type name as in `SourceFacts.types`."""
    HEADER = "header"
    FUNCTION = "function"
    """A referenced function that is neither defined in the file nor allowed."""


class GatingFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: GatingKind
    name: str
    lines: list[int] = Field(default_factory=list)
    """Where it occurs; empty for headers (SourceFacts has no lines for includes)."""


def check_gating(facts: SourceFacts, allowed: Allowed) -> list[GatingFinding]:
    """Everything in `facts` that `allowed` does not cover.

    Order: constructs (by first line, then name), `recursion`, `user_function`, types
    (by first line, then name), headers (in include order), functions (by first line,
    then name).
    """
    findings: list[GatingFinding] = []

    constructs = [
        (name, sorted(lines))
        for name, lines in facts.constructs.items()
        if lines and not (is_known_construct(name) and allowed.allows_construct(name))
    ]
    constructs.sort(key=lambda entry: (entry[1][0], entry[0]))
    findings.extend(GatingFinding(kind=GatingKind.ITEM, name=n, lines=ls) for n, ls in constructs)

    if "recursion" not in allowed.items and (recursive := set(recursive_functions(facts))):
        lines = sorted(f.line for f in facts.functions if f.name in recursive)
        findings.append(GatingFinding(kind=GatingKind.ITEM, name="recursion", lines=lines))

    if "user_function" not in allowed.items:
        lines = sorted(f.line for f in facts.functions if f.name != "main")
        if lines:
            findings.append(GatingFinding(kind=GatingKind.ITEM, name="user_function", lines=lines))

    types = [
        (name, sorted(lines))
        for name, lines in facts.types.items()
        if lines and not allowed.allows_type(name)
    ]
    types.sort(key=lambda entry: (entry[1][0], entry[0]))
    findings.extend(GatingFinding(kind=GatingKind.TYPE, name=n, lines=ls) for n, ls in types)

    for header in dict.fromkeys(facts.includes):
        if header not in allowed.headers:
            findings.append(GatingFinding(kind=GatingKind.HEADER, name=header))

    defined = {f.name for f in facts.functions}
    functions = [
        (name, sorted(lines))
        for name, lines in facts.calls.items()
        if name not in defined and name not in allowed.functions
    ]
    functions.sort(key=lambda entry: (entry[1][0] if entry[1] else 0, entry[0]))
    findings.extend(
        GatingFinding(kind=GatingKind.FUNCTION, name=n, lines=ls) for n, ls in functions
    )

    return findings
