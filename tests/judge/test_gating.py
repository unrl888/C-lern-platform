from collections.abc import Callable

import pytest

from clern.judge.gating import (
    ALWAYS_ALLOWED,
    ALWAYS_ALLOWED_TYPES,
    Allowed,
    GatingFinding,
    GatingKind,
    check_gating,
)
from clern.judge.rules import UnknownRuleItemError
from clern.sandbox.models import SourceFacts

Facts = Callable[..., SourceFacts]

HELLO = Allowed.build(headers=["stdio.h"], functions=["printf", "scanf"])


def item(name: str, lines: list[int]) -> GatingFinding:
    return GatingFinding(kind=GatingKind.ITEM, name=name, lines=lines)


class TestAllowed:
    def test_always_allowed(self) -> None:
        expected = {
            "function_def",
            "string_literal",
            "op:=",
            "op:+",
            "op:-",
            "op:*",
            "op:/",
            "op:neg",
            "op:pos",
        }
        assert expected == ALWAYS_ALLOWED
        assert all(Allowed().allows_construct(name) for name in ALWAYS_ALLOWED)
        assert not Allowed().allows_construct("op:%")

    def test_always_allowed_types(self) -> None:
        assert {"int", "void"} == ALWAYS_ALLOWED_TYPES
        assert all(Allowed().allows_type(name) for name in ALWAYS_ALLOWED_TYPES)
        assert not Allowed().allows_type("double")
        assert Allowed.build(types=["double"]).allows_type("double")

    def test_through_group(self) -> None:
        allowed = Allowed.build(items=["loop"])
        assert allowed.allows_construct("while")
        assert allowed.allows_construct("do_while")
        assert not allowed.allows_construct("if")

    def test_union(self) -> None:
        merged = Allowed.build(items=["if"], headers=["stdio.h"]) | Allowed.build(
            items=["loop"], functions=["puts"]
        )
        assert merged == Allowed.build(["if", "loop"], ["stdio.h"], ["puts"])
        types = Allowed.build(types=["char"]) | Allowed.build(types=["double"])
        assert types == Allowed.build(types=["char", "double"])

    @pytest.mark.parametrize("bad", ["call:printf", "include:stdio.h", "function:f"])
    def test_rejects_parametrised_items(self, bad: str) -> None:
        with pytest.raises(ValueError, match="cannot be allowed as an item"):
            Allowed.build(items=[bad])

    def test_types_are_not_items(self) -> None:
        with pytest.raises(ValueError, match="cannot be allowed as an item"):
            Allowed.build(items=["type:double"])

    def test_rejects_unknown_items(self) -> None:
        with pytest.raises(UnknownRuleItemError):
            Allowed.build(items=["loops"])

    def test_rejects_type_names_the_analysis_never_reports(self) -> None:
        with pytest.raises(UnknownRuleItemError, match="named by its parts"):
            Allowed.build(types=["unsigned_int"])

    @pytest.mark.parametrize(
        ("allowed", "requirement", "expected"),
        [
            (Allowed.build(items=["while"]), "loop", True),
            (Allowed.build(items=["if"]), "loop", False),
            (Allowed.build(items=["loop"]), "for", True),
            (Allowed(), "op:+", True),
            (Allowed(), "op:%", False),
            (Allowed.build(items=["recursion"]), "recursion", True),
            (Allowed(), "recursion", False),
            (Allowed.build(functions=["malloc"]), "call:malloc", True),
            (Allowed(), "call:malloc", False),
            (Allowed.build(items=["user_function"]), "call:helper", True),
            (Allowed.build(headers=["math.h"]), "include:math.h", True),
            (Allowed(), "include:math.h", False),
            (Allowed.build(items=["user_function"]), "function:gcd", True),
            (Allowed(), "function:gcd", False),
            (Allowed(), "function:main", True),
            (Allowed.build(types=["double"]), "type:double", True),
            (Allowed.build(types=["float"]), "type:double", False),
            (Allowed(), "type:int", True),
            (Allowed(), "type:size_t", False),
        ],
    )
    def test_allows_requirement(self, allowed: Allowed, requirement: str, expected: bool) -> None:
        assert allowed.allows_requirement(requirement) is expected


class TestCheckGating:
    def test_minimal_program_needs_nothing_but_its_library(self, make_facts: Facts) -> None:
        facts = make_facts(
            constructs={"function_def": [3], "string_literal": [5], "op:+": [5], "op:neg": [6]},
            calls={"printf": [5]},
            includes=["stdio.h"],
            functions=[("main", 3, ["printf"])],
        )
        assert check_gating(facts, HELLO) == []

    def test_construct_not_allowed(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"op:%": [7, 4], "if": [9], "function_def": [3]})
        assert check_gating(facts, HELLO) == [item("op:%", [4, 7]), item("if", [9])]

    def test_construct_allowed_directly(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"op:%": [4]})
        assert check_gating(facts, Allowed.build(items=["op:%"])) == []

    def test_construct_allowed_through_group(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"while": [4], "op:<": [4], "for": [8]})
        allowed = Allowed.build(items=["loop", "comparison"])
        assert check_gating(facts, allowed) == []
        assert check_gating(facts, Allowed.build(items=["loop"])) == [item("op:<", [4])]

    def test_empty_line_lists_are_ignored(self, make_facts: Facts) -> None:
        assert check_gating(make_facts(constructs={"goto": []}), Allowed()) == []

    def test_unknown_construct_from_the_sandbox_is_gated(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"generic_selection": [5]})
        assert check_gating(facts, Allowed()) == [item("generic_selection", [5])]

    def test_recursion(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("f", 3, ["f"]), ("main", 9, ["f"])])
        allowed = Allowed.build(items=["user_function"])
        assert check_gating(facts, allowed) == [item("recursion", [3])]
        allowed |= Allowed.build(items=["recursion"])
        assert check_gating(facts, allowed) == []

    def test_mutual_recursion(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[("ping", 2, ["pong"]), ("pong", 6, ["ping"]), ("main", 10, ["ping"])]
        )
        assert item("recursion", [2, 6]) in check_gating(facts, Allowed())

    def test_user_function(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("square", 3, []), ("cube", 7, []), ("main", 11, [])])
        assert check_gating(facts, Allowed()) == [item("user_function", [3, 7])]
        assert check_gating(facts, Allowed.build(items=["user_function"])) == []

    def test_main_alone_is_not_a_user_function(self, make_facts: Facts) -> None:
        assert check_gating(make_facts(functions=[("main", 1, [])]), Allowed()) == []

    def test_types(self, make_facts: Facts) -> None:
        facts = make_facts(
            types={"int": [3, 4], "void": [8], "double": [9, 5], "unsigned": [5], "size_t": [4]}
        )
        assert check_gating(facts, Allowed()) == [
            GatingFinding(kind=GatingKind.TYPE, name="size_t", lines=[4]),
            GatingFinding(kind=GatingKind.TYPE, name="double", lines=[5, 9]),
            GatingFinding(kind=GatingKind.TYPE, name="unsigned", lines=[5]),
        ]
        allowed = Allowed.build(types=["double", "size_t"])
        assert check_gating(facts, allowed) == [
            GatingFinding(kind=GatingKind.TYPE, name="unsigned", lines=[5])
        ]
        assert check_gating(facts, allowed | Allowed.build(types=["unsigned"])) == []

    def test_facts_without_types_are_not_gated_by_type(self, make_facts: Facts) -> None:
        # Facts stored before the analysis reported types.
        assert check_gating(make_facts(), Allowed()) == []

    def test_headers(self, make_facts: Facts) -> None:
        facts = make_facts(includes=["stdio.h", "string.h", "math.h"])
        assert check_gating(facts, HELLO) == [
            GatingFinding(kind=GatingKind.HEADER, name="string.h"),
            GatingFinding(kind=GatingKind.HEADER, name="math.h"),
        ]

    def test_library_functions(self, make_facts: Facts) -> None:
        facts = make_facts(calls={"printf": [5], "strlen": [9, 4], "puts": [7]})
        assert check_gating(facts, HELLO) == [
            GatingFinding(kind=GatingKind.FUNCTION, name="strlen", lines=[4, 9]),
            GatingFinding(kind=GatingKind.FUNCTION, name="puts", lines=[7]),
        ]

    def test_functions_defined_in_the_file_are_not_library_functions(
        self, make_facts: Facts
    ) -> None:
        facts = make_facts(
            calls={"twice": [9], "printf": [9]},
            functions=[("twice", 3, []), ("main", 7, ["printf", "twice"])],
        )
        allowed = HELLO | Allowed.build(items=["user_function"])
        assert check_gating(facts, allowed) == []
        # Without user functions only the definition is reported, not the call.
        assert check_gating(facts, HELLO) == [item("user_function", [3])]

    def test_order(self, make_facts: Facts) -> None:
        facts = make_facts(
            constructs={"for": [8], "if": [5], "op:%": [5]},
            types={"char": [6], "int": [2, 4]},
            calls={"strlen": [6]},
            includes=["string.h"],
            functions=[("f", 2, ["f"]), ("main", 4, ["f", "strlen"])],
        )
        findings = check_gating(facts, Allowed())
        assert [(f.kind, f.name) for f in findings] == [
            (GatingKind.ITEM, "if"),
            (GatingKind.ITEM, "op:%"),
            (GatingKind.ITEM, "for"),
            (GatingKind.ITEM, "recursion"),
            (GatingKind.ITEM, "user_function"),
            (GatingKind.TYPE, "char"),
            (GatingKind.HEADER, "string.h"),
            (GatingKind.FUNCTION, "strlen"),
        ]
