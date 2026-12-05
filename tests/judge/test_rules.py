from collections.abc import Callable

import pytest
from pydantic import ValidationError

from clern.judge.rules import (
    CONSTRUCT_ITEMS,
    DERIVED_ITEMS,
    FIXED_RULE_ITEMS,
    GROUPS,
    ItemKind,
    Occurrences,
    RuleKind,
    Rules,
    UnknownRuleItemError,
    Violation,
    check_rules,
    expand_item,
    is_valid_rule_item,
    item_occurrences,
    parse_rule_item,
    recursive_functions,
    validate_rule_item,
)
from clern.sandbox.models import BUILTIN_TYPES, SourceFacts, is_known_construct

Facts = Callable[..., SourceFacts]


# --------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------


class TestVocabulary:
    def test_group_members_are_constructs(self) -> None:
        for group, members in GROUPS.items():
            assert members, group
            assert all(is_known_construct(member) for member in members), group

    def test_names_do_not_overlap(self) -> None:
        assert not set(GROUPS) & CONSTRUCT_ITEMS
        assert not DERIVED_ITEMS & CONSTRUCT_ITEMS
        assert not DERIVED_ITEMS & set(GROUPS)

    def test_construct_items_are_exactly_the_known_constructs(self) -> None:
        assert all(is_known_construct(item) for item in CONSTRUCT_ITEMS)
        assert "op:%" in CONSTRUCT_ITEMS
        assert "op:neg" in CONSTRUCT_ITEMS
        assert "if" in CONSTRUCT_ITEMS
        assert set(FIXED_RULE_ITEMS) == CONSTRUCT_ITEMS | set(GROUPS) | DERIVED_ITEMS

    def test_group_contents(self) -> None:
        assert GROUPS["loop"] == {"for", "while", "do_while"}
        assert GROUPS["branch"] == {"if", "switch", "ternary"}
        assert GROUPS["array"] == {"array_decl", "subscript", "vla"}
        assert GROUPS["pointer"] == {
            "pointer_decl",
            "function_pointer_decl",
            "deref",
            "address_of",
            "arrow",
        }
        assert GROUPS["logical"] == {"op:&&", "op:||", "op:!"}
        assert GROUPS["inc_dec"] == {"op:++", "op:--"}
        assert GROUPS["comparison"] == {f"op:{op}" for op in ("<", ">", "<=", ">=", "==", "!=")}
        assert GROUPS["bitwise"] == {
            f"op:{op}" for op in ("&", "|", "^", "~", "<<", ">>", "&=", "|=", "^=", "<<=", ">>=")
        }
        assert GROUPS["compound_assign"] == {
            f"op:{op}" for op in ("+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "|=", "^=")
        }


class TestParse:
    @pytest.mark.parametrize(
        ("item", "kind", "name"),
        [
            ("if", ItemKind.CONSTRUCT, "if"),
            ("op:%", ItemKind.CONSTRUCT, "op:%"),
            ("op:<<=", ItemKind.CONSTRUCT, "op:<<="),
            ("loop", ItemKind.GROUP, "loop"),
            ("recursion", ItemKind.DERIVED, "recursion"),
            ("user_function", ItemKind.DERIVED, "user_function"),
            ("call:strlen", ItemKind.CALL, "strlen"),
            ("include:stdio.h", ItemKind.INCLUDE, "stdio.h"),
            ("include:sys/types.h", ItemKind.INCLUDE, "sys/types.h"),
            ("function:fib", ItemKind.FUNCTION, "fib"),
            ("type:double", ItemKind.TYPE, "double"),
            ("type:long_long", ItemKind.TYPE, "long_long"),
            ("type:size_t", ItemKind.TYPE, "size_t"),
            ("type:uint8_t", ItemKind.TYPE, "uint8_t"),
        ],
    )
    def test_valid(self, item: str, kind: ItemKind, name: str) -> None:
        parsed = parse_rule_item(item)
        assert (parsed.kind, parsed.name) == (kind, name)
        assert validate_rule_item(item) == item
        assert is_valid_rule_item(item)

    @pytest.mark.parametrize(
        ("item", "suggestion"),
        [
            ("loops", "loop"),
            ("recursive", "recursion"),
            ("whlie", "while"),
            ("do", "do_while"),
            ("%", "op:%"),
            ("&&", "op:&&"),
            ("calls:strlen", "call:strlen"),
            ("inclde:stdio.h", "include:stdio.h"),
            ("strlen", "call:strlen"),
            ("stdio.h", "include:stdio.h"),
            ("user_functions", "user_function"),
            ("op:%%", "op:%"),
            ("double", "type:double"),
            ("long_long", "type:long_long"),
            ("types:char", "type:char"),
        ],
    )
    def test_unknown_with_suggestion(self, item: str, suggestion: str) -> None:
        with pytest.raises(UnknownRuleItemError) as caught:
            validate_rule_item(item)
        assert suggestion in caught.value.suggestions
        assert repr(suggestion) in str(caught.value)
        assert caught.value.item == item
        assert not is_valid_rule_item(item)

    def test_unknown_without_suggestion_lists_the_vocabulary(self) -> None:
        with pytest.raises(UnknownRuleItemError) as caught:
            validate_rule_item("zzz qqq")
        assert caught.value.suggestions == []
        message = str(caught.value)
        assert "loop" in message
        assert "call:<function>" in message

    def test_unknown_operator_does_not_recurse(self) -> None:
        with pytest.raises(UnknownRuleItemError):
            validate_rule_item("op:**")

    @pytest.mark.parametrize(
        ("item", "reason"),
        [
            ("call:", "C identifier"),
            ("call:1abc", "C identifier"),
            ("function:my-func", "C identifier"),
            ("include:<stdio.h>", "header name"),
            ("include:", "header name"),
            ("type:", "type name"),
            ("type:long long", "type name"),
            ("type:char*", "type name"),
            # Spellings the analysis never reports would silently match nothing.
            ("type:unsigned_int", "named by its parts"),
            ("type:long_int", "named by its parts"),
            ("type:unsigned_long_long", "named by its parts"),
            ("type:_Bool", "named 'bool'"),
            ("type:_Complex", "named 'complex'"),
        ],
    )
    def test_malformed_parameter(self, item: str, reason: str) -> None:
        with pytest.raises(UnknownRuleItemError, match=reason):
            validate_rule_item(item)

    def test_expand(self) -> None:
        assert expand_item("while") == frozenset({"while"})
        assert expand_item("loop") == GROUPS["loop"]
        assert expand_item("recursion") is None
        assert expand_item("call:puts") is None
        assert expand_item("type:double") is None

    def test_every_builtin_type_is_a_valid_item(self) -> None:
        assert all(is_valid_rule_item(f"type:{name}") for name in BUILTIN_TYPES)


# --------------------------------------------------------------------------------------
# Counting
# --------------------------------------------------------------------------------------


class TestRecursion:
    def test_direct(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("fact", 3, ["fact"]), ("main", 9, ["fact", "printf"])])
        assert recursive_functions(facts) == ["fact"]

    def test_mutual(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[
                ("is_even", 1, ["is_odd"]),
                ("is_odd", 6, ["is_even"]),
                ("main", 11, ["is_even"]),
            ]
        )
        assert recursive_functions(facts) == ["is_even", "is_odd"]

    def test_calls_itself_only_through_another(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[
                ("a", 1, ["b"]),
                ("b", 5, ["c"]),
                ("c", 9, ["a"]),
                ("d", 13, ["a"]),
                ("main", 17, ["d"]),
            ]
        )
        assert recursive_functions(facts) == ["a", "b", "c"]

    def test_caller_of_a_recursive_function_is_not_recursive(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[("helper", 1, ["helper"]), ("wrapper", 5, ["helper"]), ("main", 9, [])]
        )
        assert recursive_functions(facts) == ["helper"]

    def test_no_cycle(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[("a", 1, ["b", "printf"]), ("b", 5, ["printf"]), ("main", 9, ["a", "b"])]
        )
        assert recursive_functions(facts) == []

    def test_functions_not_defined_in_the_file_are_ignored(self, make_facts: Facts) -> None:
        # `qsort` calling back into the file is invisible: only defined functions count.
        facts = make_facts(functions=[("cmp", 1, []), ("main", 5, ["qsort", "cmp"])])
        assert recursive_functions(facts) == []

    def test_main_can_be_recursive(self, make_facts: Facts) -> None:
        assert recursive_functions(make_facts(functions=[("main", 1, ["main"])])) == ["main"]


class TestOccurrences:
    def test_construct(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"if": [3, 7, 7], "for": [5]})
        assert item_occurrences("if", facts) == Occurrences(3, (3, 7, 7))
        assert item_occurrences("while", facts) == Occurrences(0)

    def test_operator(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"op:%": [4, 9]})
        assert item_occurrences("op:%", facts) == Occurrences(2, (4, 9))

    def test_group_merges_members(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"for": [10], "while": [3, 12], "if": [5]})
        assert item_occurrences("loop", facts) == Occurrences(3, (3, 10, 12))

    def test_recursion(self, make_facts: Facts) -> None:
        facts = make_facts(
            functions=[("odd", 8, ["even"]), ("even", 2, ["odd"]), ("main", 14, ["even"])]
        )
        assert item_occurrences("recursion", facts) == Occurrences(2, (2, 8))

    def test_user_function(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("square", 3, []), ("main", 8, ["square"])])
        assert item_occurrences("user_function", facts) == Occurrences(1, (3,))
        only_main = make_facts(functions=[("main", 3, [])])
        assert item_occurrences("user_function", only_main) == Occurrences(0)

    def test_call(self, make_facts: Facts) -> None:
        facts = make_facts(calls={"strlen": [6, 9], "printf": [10]})
        assert item_occurrences("call:strlen", facts) == Occurrences(2, (6, 9))
        assert item_occurrences("call:malloc", facts) == Occurrences(0)

    def test_include(self, make_facts: Facts) -> None:
        facts = make_facts(includes=["stdio.h", "string.h"])
        assert item_occurrences("include:string.h", facts) == Occurrences(1)
        assert item_occurrences("include:math.h", facts) == Occurrences(0)

    def test_function(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("fib", 4, ["fib"]), ("main", 10, ["fib"])])
        assert item_occurrences("function:fib", facts) == Occurrences(1, (4,))
        assert item_occurrences("function:gcd", facts) == Occurrences(0)

    def test_type(self, make_facts: Facts) -> None:
        facts = make_facts(types={"double": [9, 5], "int": [3]})
        assert item_occurrences("type:double", facts) == Occurrences(2, (5, 9))
        assert item_occurrences("type:float", facts) == Occurrences(0)


# --------------------------------------------------------------------------------------
# Rules model
# --------------------------------------------------------------------------------------


class TestRulesModel:
    def test_defaults_are_empty(self) -> None:
        assert Rules().empty
        assert not Rules(forbid=["if"]).empty

    def test_unknown_item_is_rejected_with_suggestion(self) -> None:
        with pytest.raises(ValidationError) as caught:
            Rules.model_validate({"forbid": ["if", "loops"]})
        (error,) = caught.value.errors()
        assert error["loc"] == ("forbid", 1)
        assert "did you mean 'loop'" in error["msg"]

    def test_unknown_max_count_key(self) -> None:
        with pytest.raises(ValidationError) as caught:
            Rules.model_validate({"max_count": {"fro": 1}})
        assert "did you mean 'for'" in str(caught.value)

    def test_negative_bound(self) -> None:
        with pytest.raises(ValidationError):
            Rules.model_validate({"max_count": {"loop": -1}})

    def test_unknown_key(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs"):
            Rules.model_validate({"forbidden": ["if"]})

    def test_duplicates(self) -> None:
        with pytest.raises(ValidationError, match="'if' is listed twice in forbid"):
            Rules(forbid=["if", "if"])

    @pytest.mark.parametrize(
        ("forbid", "require"),
        [(["if"], ["if"]), (["loop"], ["while"]), (["pointer"], ["address_of"])],
    )
    def test_required_and_forbidden(self, forbid: list[str], require: list[str]) -> None:
        with pytest.raises(ValidationError, match="is required but forbidden"):
            Rules(forbid=forbid, require=require)

    def test_required_but_max_zero(self) -> None:
        with pytest.raises(ValidationError, match="max_count allows 0"):
            Rules(require=["recursion"], max_count={"recursion": 0})

    def test_max_count_of_forbidden(self) -> None:
        with pytest.raises(ValidationError, match="pointless"):
            Rules(forbid=["loop"], max_count={"for": 1})

    def test_compatible_combinations(self) -> None:
        Rules(require=["loop"], forbid=["for"])
        Rules(require=["loop"], max_count={"loop": 1})
        Rules(require=["recursion"], forbid=["loop"], max_count={"user_function": 2})


class TestCheckRules:
    def test_no_violations(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"while": [4]}, calls={"printf": [5]})
        rules = Rules(forbid=["for", "call:strlen"], require=["loop"], max_count={"loop": 1})
        assert check_rules(rules, facts) == []

    def test_forbid(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"if": [4, 9], "ternary": [6]})
        assert check_rules(Rules(forbid=["branch"]), facts) == [
            Violation(kind=RuleKind.FORBID, item="branch", count=3, lines=[4, 6, 9])
        ]

    def test_forbid_call(self, make_facts: Facts) -> None:
        facts = make_facts(calls={"strlen": [7]})
        assert check_rules(Rules(forbid=["call:strlen"]), facts) == [
            Violation(kind=RuleKind.FORBID, item="call:strlen", count=1, lines=[7])
        ]

    def test_types(self, make_facts: Facts) -> None:
        facts = make_facts(types={"double": [4, 6], "int": [3]})
        rules = Rules(forbid=["type:double"], require=["type:long_long"])
        assert check_rules(rules, facts) == [
            Violation(kind=RuleKind.FORBID, item="type:double", count=2, lines=[4, 6]),
            Violation(kind=RuleKind.REQUIRE, item="type:long_long", count=0),
        ]
        assert check_rules(Rules(forbid=["type:float"], require=["type:int"]), facts) == []

    def test_forbid_include_has_no_lines(self, make_facts: Facts) -> None:
        facts = make_facts(includes=["stdio.h", "string.h"])
        assert check_rules(Rules(forbid=["include:string.h"]), facts) == [
            Violation(kind=RuleKind.FORBID, item="include:string.h", count=1)
        ]

    def test_require(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"for": [3]}, functions=[("main", 1, [])])
        assert check_rules(Rules(require=["recursion", "for"]), facts) == [
            Violation(kind=RuleKind.REQUIRE, item="recursion", count=0)
        ]

    def test_require_recursion_satisfied_by_mutual_recursion(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("a", 1, ["b"]), ("b", 4, ["a"]), ("main", 7, ["a"])])
        assert check_rules(Rules(require=["recursion"]), facts) == []

    def test_forbid_recursion(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("f", 2, ["f"]), ("main", 8, ["f"])])
        assert check_rules(Rules(forbid=["recursion"]), facts) == [
            Violation(kind=RuleKind.FORBID, item="recursion", count=1, lines=[2])
        ]

    def test_require_function(self, make_facts: Facts) -> None:
        facts = make_facts(functions=[("main", 1, [])])
        assert check_rules(Rules(require=["function:gcd"]), facts) == [
            Violation(kind=RuleKind.REQUIRE, item="function:gcd", count=0)
        ]

    def test_max_count(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"for": [3, 5], "while": [9]})
        assert check_rules(Rules(max_count={"loop": 2, "for": 2}), facts) == [
            Violation(kind=RuleKind.MAX_COUNT, item="loop", count=3, bound=2, lines=[3, 5, 9])
        ]

    def test_order_is_forbid_require_max_count(self, make_facts: Facts) -> None:
        facts = make_facts(constructs={"for": [3, 5], "if": [4]})
        rules = Rules(max_count={"for": 1}, require=["while"], forbid=["if"])
        assert [v.kind for v in check_rules(rules, facts)] == [
            RuleKind.FORBID,
            RuleKind.REQUIRE,
            RuleKind.MAX_COUNT,
        ]
