"""Task rules ("no `if`", "must be recursive", "at most one loop") checked on `SourceFacts`.

One vocabulary of *rule items* is used by task rules and by concept gating:

- a construct name for which `is_known_construct` is true: `if`, `while`, `op:%`, ...
- a group alias from `GROUPS`: `loop`, `branch`, `array`, ...
- a derived item: `recursion`, `user_function`;
- a parametrised item: `call:<function>`, `include:<header>`, `function:<name>`,
  `type:<name>` (a built-in type from `BUILTIN_TYPES` or a typedef of a header).

Every item has a count and a list of lines for given `SourceFacts` (`item_occurrences`).
"""

import difflib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from clern.sandbox.models import (
    BINARY_OPCODES,
    BUILTIN_TYPES,
    CONSTRUCTS,
    UNARY_OPCODES,
    SourceFacts,
    is_known_construct,
)

# --------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------

_COMPARISON_OPS = ("<", ">", "<=", ">=", "==", "!=")
_COMPOUND_ASSIGN_OPS = tuple(
    sorted(op for op in BINARY_OPCODES if op.endswith("=") and op not in (*_COMPARISON_OPS, "="))
)
_BITWISE_OPS = ("&", "|", "^", "~", "<<", ">>", "&=", "|=", "^=", "<<=", ">>=")


def _ops(*ops: str) -> frozenset[str]:
    return frozenset(f"op:{op}" for op in ops)


GROUPS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "loop": frozenset({"for", "while", "do_while"}),
        "branch": frozenset({"if", "switch", "ternary"}),
        "array": frozenset({"array_decl", "subscript", "vla"}),
        "pointer": frozenset(
            {"pointer_decl", "function_pointer_decl", "deref", "address_of", "arrow"}
        ),
        "bitwise": _ops(*_BITWISE_OPS),
        "logical": _ops("&&", "||", "!"),
        "comparison": _ops(*_COMPARISON_OPS),
        "inc_dec": _ops("++", "--"),
        "compound_assign": _ops(*_COMPOUND_ASSIGN_OPS),
    }
)
"""Group alias -> the constructs it stands for."""

DERIVED_ITEMS: frozenset[str] = frozenset({"recursion", "user_function"})
"""`recursion`: a function defined in the file lies on a cycle of the call graph of the
functions defined in the file. `user_function`: a function other than `main` is defined."""

PARAMETRISED_PREFIXES: tuple[str, ...] = ("call", "include", "function", "type")

_TYPE_WORDS: frozenset[str] = frozenset(part for name in BUILTIN_TYPES for part in name.split("_"))
"""The words built-in type names are made of."""

CONSTRUCT_ITEMS: frozenset[str] = frozenset(
    {*CONSTRUCTS, *(f"op:{op}" for op in BINARY_OPCODES | UNARY_OPCODES)}
)
"""Every valid construct name, operators included."""

FIXED_RULE_ITEMS: frozenset[str] = frozenset({*CONSTRUCT_ITEMS, *GROUPS, *DERIVED_ITEMS})
"""Every rule item that takes no parameter."""

IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
HEADER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_+.-]*)*")

_SYNONYMS: Mapping[str, str] = MappingProxyType(
    {
        "do": "do_while",
        "for_loop": "for",
        "while_loop": "while",
        "loops": "loop",
        "conditional": "ternary",
        "?:": "ternary",
        "index": "subscript",
        "array_access": "subscript",
        "global": "global_var",
        "static": "static_var",
        "struct": "struct_decl",
        "union": "union_decl",
        "enum": "enum_decl",
        "define": "macro_def",
        "#define": "macro_def",
        "macro": "macro_def",
        "recursive": "recursion",
        "functions": "user_function",
        "function": "user_function",
        "pointers": "pointer",
        "arrays": "array",
    }
)


class ItemKind(StrEnum):
    CONSTRUCT = "construct"
    GROUP = "group"
    DERIVED = "derived"
    CALL = "call"
    INCLUDE = "include"
    FUNCTION = "function"
    TYPE = "type"


@dataclass(frozen=True)
class ParsedItem:
    kind: ItemKind
    name: str
    """The construct, group or derived item itself, or the parameter of `call:`,
    `include:`, `function:` and `type:`."""


class UnknownRuleItemError(ValueError):
    """A rule item outside the vocabulary. `suggestions` are the closest valid items."""

    def __init__(self, item: str, suggestions: list[str], reason: str | None = None) -> None:
        self.item = item
        self.suggestions = suggestions
        self.reason = reason
        super().__init__(self._message())

    def _message(self) -> str:
        text = f"unknown rule item {self.item!r}"
        if self.reason:
            text += f": {self.reason}"
        if self.suggestions:
            return text + "; did you mean " + " or ".join(map(repr, self.suggestions)) + "?"
        if self.reason:
            return text
        return (
            text
            + "; expected a construct such as 'if' or 'op:%', a group ("
            + ", ".join(sorted(GROUPS))
            + "), 'recursion', 'user_function', 'call:<function>', 'include:<header>',"
            " 'function:<name>' or 'type:<name>'"
        )


def type_name_problem(name: str) -> str | None:
    """Why `name` cannot be a type name, when it is a C identifier; None when it can.

    Any identifier may be a typedef of a header, so only the spellings of built-in types
    that the analysis never reports are refused: they would silently match nothing.
    """
    if name in BUILTIN_TYPES:
        return None
    if name in ("_Bool", "_Complex"):
        return f"the type is named {name[1:].lower()!r}"
    if all(part in _TYPE_WORDS for part in name.split("_")):
        return (
            "a built-in type is named by its parts: 'unsigned long long' is "
            "'type:unsigned' and 'type:long_long'; the parts are "
            + ", ".join(sorted(BUILTIN_TYPES))
        )
    return None


def _classify(item: str) -> ParsedItem | str | None:
    """The parsed item; a reason string for a malformed parametrised item; None otherwise."""
    if is_known_construct(item):
        return ParsedItem(ItemKind.CONSTRUCT, item)
    if item in GROUPS:
        return ParsedItem(ItemKind.GROUP, item)
    if item in DERIVED_ITEMS:
        return ParsedItem(ItemKind.DERIVED, item)
    prefix, colon, argument = item.partition(":")
    if not (colon and prefix in PARAMETRISED_PREFIXES):
        return None
    kind = ItemKind(prefix)
    if kind is ItemKind.INCLUDE:
        if HEADER_RE.fullmatch(argument):
            return ParsedItem(kind, argument)
        return "expected a header name such as 'include:stdio.h'"
    if kind is ItemKind.TYPE:
        if not IDENTIFIER_RE.fullmatch(argument):
            return "expected a type name such as 'type:double' or 'type:long_long'"
        return type_name_problem(argument) or ParsedItem(kind, argument)
    if IDENTIFIER_RE.fullmatch(argument):
        return ParsedItem(kind, argument)
    return f"expected a C identifier such as '{prefix}:strlen'"


def parse_rule_item(item: str) -> ParsedItem:
    """Classify a rule item; raises `UnknownRuleItemError` when it is not valid."""
    parsed = _classify(item)
    if isinstance(parsed, ParsedItem):
        return parsed
    if isinstance(parsed, str):
        raise UnknownRuleItemError(item, [], parsed)
    raise UnknownRuleItemError(item, suggest_rule_items(item))


def is_valid_rule_item(item: str) -> bool:
    return isinstance(_classify(item), ParsedItem)


def validate_rule_item(item: str) -> str:
    """Return `item` unchanged when it is valid, raise `UnknownRuleItemError` otherwise."""
    parse_rule_item(item)
    return item


def suggest_rule_items(item: str, limit: int = 3) -> list[str]:
    """The valid rule items closest to a misspelt one, best first."""
    found: list[str] = []
    if item in _SYNONYMS:
        found.append(_SYNONYMS[item])
    if is_known_construct(f"op:{item}"):
        found.append(f"op:{item}")
    prefix, colon, argument = item.partition(":")
    if colon:
        for close in difflib.get_close_matches(
            prefix, [*PARAMETRISED_PREFIXES, "op"], n=2, cutoff=0.5
        ):
            candidate = f"{close}:{argument}"
            if is_valid_rule_item(candidate):
                found.append(candidate)
    if item in BUILTIN_TYPES:
        found.append(f"type:{item}")
    found.extend(difflib.get_close_matches(item, sorted(FIXED_RULE_ITEMS), n=limit, cutoff=0.6))
    if IDENTIFIER_RE.fullmatch(item) and not found:
        found.append(f"call:{item}")
    if item.endswith(".h") and HEADER_RE.fullmatch(item):
        found.append(f"include:{item}")
    return list(dict.fromkeys(found))[:limit]


def expand_item(item: str) -> frozenset[str] | None:
    """Constructs a construct or group item stands for; None for other kinds."""
    parsed = parse_rule_item(item)
    if parsed.kind is ItemKind.CONSTRUCT:
        return frozenset({item})
    if parsed.kind is ItemKind.GROUP:
        return GROUPS[item]
    return None


# --------------------------------------------------------------------------------------
# Counting
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Occurrences:
    count: int
    lines: tuple[int, ...] = field(default=())
    """Sorted, one entry per occurrence when lines are known (none for `include:`)."""


def recursive_functions(facts: SourceFacts) -> list[str]:
    """Functions defined in the file that lie on a cycle of the file's own call graph.

    Only functions defined in the file are nodes; a call to anything else is ignored.
    Covers direct recursion (`f` calls `f`) and mutual recursion (`f` -> `g` -> `f`).
    A reference counts as a call, so a function that takes its own address is recursive.
    Returned in source order.
    """
    graph: dict[str, set[str]] = {}
    for function in facts.functions:
        graph.setdefault(function.name, set()).update(function.calls)
    for callees in graph.values():
        callees.intersection_update(graph)

    def on_cycle(start: str) -> bool:
        seen: set[str] = set()
        stack = list(graph[start])
        while stack:
            name = stack.pop()
            if name == start:
                return True
            if name not in seen:
                seen.add(name)
                stack.extend(graph[name])
        return False

    return [name for name in dict.fromkeys(f.name for f in facts.functions) if on_cycle(name)]


def _definition_lines(facts: SourceFacts, names: Iterable[str]) -> tuple[int, ...]:
    wanted = set(names)
    return tuple(sorted(f.line for f in facts.functions if f.name in wanted))


def item_occurrences(item: str, facts: SourceFacts) -> Occurrences:
    """How often, and on which lines, a rule item occurs in the analysed file.

    - construct: its occurrences; group: the occurrences of all its members;
    - `recursion`: the recursive functions, at their definition lines;
    - `user_function`: the functions other than `main`, at their definition lines;
    - `call:f`: references to `f`; `function:f`: definitions of `f`;
    - `type:t`: the declarations, typedefs, casts, compound literals and `sizeof(type)`
      that name `t`;
    - `include:h`: how often `h` is included directly (no line numbers are known).
    """
    parsed = parse_rule_item(item)
    match parsed.kind:
        case ItemKind.CONSTRUCT | ItemKind.GROUP:
            members = GROUPS.get(item, frozenset({item}))
            lines = sorted(line for name in members for line in facts.constructs.get(name, ()))
            return Occurrences(len(lines), tuple(lines))
        case ItemKind.DERIVED:
            if item == "recursion":
                names = recursive_functions(facts)
            else:
                names = [f.name for f in facts.functions if f.name != "main"]
            lines_ = _definition_lines(facts, names)
            return Occurrences(len(lines_), lines_)
        case ItemKind.CALL:
            call_lines = tuple(sorted(facts.calls.get(parsed.name, ())))
            return Occurrences(len(call_lines), call_lines)
        case ItemKind.FUNCTION:
            def_lines = _definition_lines(facts, [parsed.name])
            return Occurrences(len(def_lines), def_lines)
        case ItemKind.TYPE:
            type_lines = tuple(sorted(facts.types.get(parsed.name, ())))
            return Occurrences(len(type_lines), type_lines)
        case ItemKind.INCLUDE:
            return Occurrences(facts.includes.count(parsed.name))


# --------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------


def _rule_item(item: str) -> str:
    try:
        return validate_rule_item(item)
    except UnknownRuleItemError as error:
        raise PydanticCustomError("rule_item", str(error)) from None


RuleItem = Annotated[str, AfterValidator(_rule_item)]
"""A string validated as a rule item; the error names the closest valid items."""


def _covers(wide: str, narrow: str) -> bool:
    """True when every occurrence of `narrow` is also an occurrence of `wide`."""
    if wide == narrow:
        return True
    wide_set, narrow_set = expand_item(wide), expand_item(narrow)
    return wide_set is not None and narrow_set is not None and narrow_set <= wide_set


class Rules(BaseModel):
    """Restrictions on how a task may be solved."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    forbid: list[RuleItem] = Field(default_factory=list)
    """Violated when the item occurs at all."""
    require: list[RuleItem] = Field(default_factory=list)
    """Violated when the item does not occur."""
    max_count: dict[RuleItem, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    """Violated when the item occurs more often than the bound."""

    @model_validator(mode="after")
    def _consistent(self) -> "Rules":
        problems: list[str] = []
        for name, items in (("forbid", self.forbid), ("require", self.require)):
            seen: set[str] = set()
            for item in items:
                if item in seen:
                    problems.append(f"{item!r} is listed twice in {name}")
                seen.add(item)
        for required in self.require:
            for forbidden in self.forbid:
                if _covers(forbidden, required):
                    problems.append(f"{required!r} is required but forbidden by {forbidden!r}")
            if self.max_count.get(required) == 0:
                problems.append(f"{required!r} is required but max_count allows 0")
        for item in self.max_count:
            for forbidden in self.forbid:
                if _covers(forbidden, item):
                    problems.append(
                        f"max_count of {item!r} is pointless: {forbidden!r} is forbidden"
                    )
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @property
    def empty(self) -> bool:
        return not (self.forbid or self.require or self.max_count)


class RuleKind(StrEnum):
    FORBID = "forbid"
    REQUIRE = "require"
    MAX_COUNT = "max_count"


class Violation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: RuleKind
    item: str
    count: int
    """How often the item occurs in the source."""
    bound: int | None = None
    """The `max_count` bound; None for `forbid` and `require`."""
    lines: list[int] = Field(default_factory=list)
    """Where it occurs; empty when it does not occur or lines are unknown (`include:`)."""


def check_rules(rules: Rules, facts: SourceFacts) -> list[Violation]:
    """All violations, in the order: forbid, require, max_count (each in rule order)."""
    violations: list[Violation] = []
    for item in rules.forbid:
        found = item_occurrences(item, facts)
        if found.count > 0:
            violations.append(
                Violation(
                    kind=RuleKind.FORBID, item=item, count=found.count, lines=list(found.lines)
                )
            )
    for item in rules.require:
        if item_occurrences(item, facts).count == 0:
            violations.append(Violation(kind=RuleKind.REQUIRE, item=item, count=0))
    for item, bound in rules.max_count.items():
        found = item_occurrences(item, facts)
        if found.count > bound:
            violations.append(
                Violation(
                    kind=RuleKind.MAX_COUNT,
                    item=item,
                    count=found.count,
                    bound=bound,
                    lines=list(found.lines),
                )
            )
    return violations
