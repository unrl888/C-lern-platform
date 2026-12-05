"""Source analysis: `SourceFacts` from clang's JSON AST, checked line by line.

The expected values were read off the programs in `programs/` by hand. Every result also
goes through `check_facts` (known construct names, sorted 1-based lines).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.sandbox.models import FunctionFacts, SourceFacts

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker


async def facts_of(c: CRunner, name: str, *extra_files: str) -> SourceFacts:
    result = await c.analyse(name, extra_files=extra_files)
    assert result.ok, result.error
    assert result.facts is not None
    assert result.error == ""
    return result.facts


async def test_every_kind_of_construct(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_features.c")
    assert facts.includes == ["stdio.h", "stdlib.h", "string.h", "ctype.h"]
    assert facts.constructs == {
        "address_of": [29],
        "array_decl": [30, 31],
        "arrow": [49],
        "break": [39, 52, 54],
        "cast": [34],
        "char_literal": [33],
        "continue": [44],
        "do_while": [46],
        "enum_decl": [16],
        "float_literal": [32],
        "for": [36],
        "function_def": [22, 26],
        "global_var": [20],
        "if": [38],
        "member": [51],
        "op:!": [57],
        "op:*": [23, 57],
        "op:++": [36, 47],
        "op:+=": [51],
        "op:--": [43],
        "op:<": [36, 48],
        "op:=": [37, 56],
        "op:>": [38, 42],
        "op:neg": [56],
        "pointer_decl": [29],
        "sizeof": [57],
        "static_var": [27],
        "string_literal": [31, 57],
        "struct_decl": [6],
        "subscript": [37, 38],
        "switch": [49],
        "ternary": [56],
        "typedef": [18],
        "union_decl": [11],
        "while": [42],
    }
    # `isdigit` is a glibc macro: neither it nor the subscript, `&` and casts it expands
    # to on line 56 are spelled in the file, so none of them count.
    assert facts.calls == {"printf": [57], "square": [37], "strlen": [34]}
    assert facts.functions == [
        FunctionFacts(name="square", line=22, calls=[]),
        FunctionFacts(name="main", line=26, calls=["printf", "square", "strlen"]),
    ]


async def test_goto_comma_compound_literal_and_preprocessor(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_misc.c")
    # The computed include has no name as written; commented-out directives do not count.
    assert facts.includes == ["stdio.h"]
    assert facts.constructs == {
        "compound_literal": [22],
        "computed_include": [3],
        "deref": [16],
        "function_def": [10, 14],
        "goto": [20],
        "if": [19],
        "label": [17],
        "macro_def": [2],
        "member": [11],
        "op:++": [18],
        "op:+=": [18],
        "op:,": [18],
        "op:<": [19],
        "op:~": [24],
        "pointer_decl": [16],
        "sizeof": [16],
        "string_literal": [24, 24],
        "struct_decl": [8],
    }
    assert facts.calls == {"first": [22], "free": [23], "malloc": [16], "printf": [24]}
    assert facts.functions == [
        FunctionFacts(name="first", line=10, calls=[]),
        FunctionFacts(name="main", line=14, calls=["first", "free", "malloc", "printf"]),
    ]


async def test_code_from_a_header_macro_does_not_count(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_assert.c")
    assert "ternary" not in facts.constructs  # assert() expands to a conditional
    assert facts.constructs == {
        "function_def": [4],
        "op:>": [6],  # the argument is spelled by the user, so it counts
        "string_literal": [7],
    }
    assert facts.calls == {"printf": [7]}


async def test_code_from_a_user_macro_counts(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_user_macro.c")
    # MAX(SQR(a), b) expands SQR(a) twice; both copies are spelled on line 3.
    assert facts.constructs == {
        "function_def": [6],
        "macro_def": [3, 4],
        "op:*": [3, 3],
        "op:>": [4],
        "string_literal": [8],
        "ternary": [4],
    }


async def test_function_pointers(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_function_pointer.c")
    assert facts.constructs["function_pointer_decl"] == [7, 12]
    assert facts.constructs["indirect_call"] == [8]
    assert "pointer_decl" not in facts.constructs
    # `add` is never called by name, only referenced through its address.
    assert facts.calls == {"add": [12], "apply": [13], "printf": [13]}
    assert facts.functions == [
        FunctionFacts(name="add", line=3, calls=[]),
        FunctionFacts(name="apply", line=7, calls=[]),
        FunctionFacts(name="main", line=11, calls=["add", "apply", "printf"]),
    ]


async def test_recursion_is_visible_in_function_calls(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_recursion.c")
    assert facts.functions == [
        FunctionFacts(name="factorial", line=5, calls=["factorial"]),
        FunctionFacts(name="is_even", line=9, calls=["is_odd"]),
        FunctionFacts(name="is_odd", line=16, calls=["is_even"]),
        FunctionFacts(name="main", line=23, calls=["factorial", "is_even", "printf"]),
    ]
    # The prototype on line 3 is not a definition.
    assert facts.constructs["function_def"] == [5, 9, 16, 23]
    assert facts.calls["is_odd"] == [13]
    assert facts.constructs["ternary"] == [6]


async def test_declarations_use_the_desugared_type(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_types.c")
    assert facts.constructs == {
        "address_of": [32],
        # typedef'd array field and variable, `int values[]` parameter, VLA, `char *argv[]`
        "array_decl": [8, 17, 18, 27, 28],
        "deref": [33],
        "for": [20],
        "function_def": [13, 17, 27],
        "function_pointer_decl": [10, 30],
        "indirect_call": [33],
        "op:%": [21, 22],
        "op:++": [20],
        "op:+=": [22],
        "op:<": [20],
        "op:=": [21],
        "pointer_decl": [9, 29, 32],
        "string_literal": [33],
        "struct_decl": [7],
        "subscript": [21, 21, 22, 29],
        "typedef": [3, 4, 5],
        "vla": [18],
    }
    assert facts.calls == {"identity": [30], "printf": [33], "sum": [33]}
    # A typedef of the file is counted where it is defined, by what it is made of; the
    # declarations that use it (8-10, 28-30) name no type. `int values[]` is an `int`.
    assert facts.types == {
        "char": [4, 27],
        "int": [3, 5, 13, 13, 17, 17, 17, 17, 18, 19, 20, 27, 27, 31, 32],
    }


async def test_type_names(c: CRunner) -> None:
    facts = await facts_of(c, "analysis_type_names.c")
    assert facts.types == {
        "bool": [27],  # a macro of stdbool.h for _Bool
        "char": [11, 11, 18, 18, 19, 29, 30, 38, 38],  # unnamed parameters count too
        "double": [10, 14, 31],  # return types; `REAL ratio` through the file's macro
        "float": [10, 14, 31],  # parameters; the cast on line 31
        # 12: the return type, `int (*f)(long)` and the unnamed parameter. `main(void)`
        # on line 24 names `int` only. 28: `unsigned` is `unsigned int`. 36: `signed int`.
        "int": [12, 12, 12, 24, 28, 33, 36, 43],
        "long": [12, 32, 40, 41],  # `long int` is `long`; 41 is the cast, not the sizeof
        "long_double": [26, 35],  # sizeof(long double); a field of an unnamed struct
        "long_long": [5],  # the typedef; `big count` on line 25 names nothing
        "short": [6, 37],  # a field; `short int`
        "signed": [29],
        "size_t": [26],  # a typedef of a header is a type of its own
        "unsigned": [5, 28, 30, 40],
        "void": [11, 18, 44],  # return types and the cast to `const void *`
    }


async def test_included_user_header_is_not_counted(c: CRunner) -> None:
    facts = await facts_of(c, "multi_util.c", "multi_util.h")
    assert facts.includes == ["multi_util.h"]
    # The header's #define and prototype belong to the header, not to this file.
    assert facts.constructs == {"function_def": [3], "op:*": [4]}
    assert facts.calls == {}
    assert facts.functions == [FunctionFacts(name="triple", line=3, calls=[])]


async def test_syntax_error_gives_clang_diagnostics(c: CRunner) -> None:
    result = await c.analyse("analysis_syntax_error.c")
    assert not result.ok
    assert result.facts is None
    assert "analysis_syntax_error.c:2:" in result.error
    assert "expected ';'" in result.error


async def test_missing_include_fails_the_analysis(c: CRunner) -> None:
    # multi_main.c includes "multi_util.h", which is not part of this job.
    result = await c.analyse("multi_main.c")
    assert not result.ok
    assert result.facts is None
    assert "multi_util.h" in result.error


async def test_flags_are_passed_to_clang(c: CRunner) -> None:
    # In C89, a declaration after a statement is an error with -pedantic-errors.
    result = await c.analyse("analysis_misc.c", flags=("-std=c89", "-pedantic-errors"))
    assert not result.ok
    assert "error" in result.error
