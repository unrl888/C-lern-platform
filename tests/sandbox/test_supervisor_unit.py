"""Pure parts of the supervisor (sandbox-image/clern_supervisor), run on the host.

Also keeps the supervisor in step with the contract and with the host: defaults,
vocabulary, protocol version and the constants both sides rely on.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from clern.sandbox import SandboxSettings, docker, models
from clern.sandbox.models import Analysis, Build, Job, Limits, TestCase

IMAGE_DIR = Path(__file__).resolve().parents[2] / "sandbox-image"

# -- types as clang prints them -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "top", "function_pointer", "variable_length"),
    [
        ("int", None, False, False),
        ("unsigned long", None, False, False),
        ("struct point", None, False, False),
        ("struct (unnamed struct at main.c:3:9)", None, False, False),
        ("int *", "pointer", False, False),
        ("const char *const *", "pointer", False, False),
        ("struct (unnamed struct at main.c:3:9) *", "pointer", False, False),
        ("int *restrict", "pointer", False, False),
        ("int[8]", "array", False, False),
        ("int[]", "array", False, False),
        ("char *[3]", "array", False, False),
        ("int[2][8]", "array", False, False),
        ("int[n]", "array", False, True),
        ("int[n + 1][8]", "array", False, True),
        ("int[2][n]", "array", False, True),
        ("int (*)[n]", "pointer", False, False),
        ("int (*)[8]", "pointer", False, False),
        ("int (*)(int)", "pointer", True, False),
        ("char *(*)(const char *, ...)", "pointer", True, False),
        ("void (*(*)(int))(void)", "pointer", True, False),
        ("int (*[3])(int)", "array", False, False),
        ("int (int)", "function", False, False),
        ("int (**)(int)", "pointer", False, False),
    ],
)
def test_type_shape(
    supervisor: ModuleType,
    text: str,
    top: str | None,
    function_pointer: bool,
    variable_length: bool,
) -> None:
    shape = supervisor.analysis.type_shape(text)
    assert shape.top == top, shape
    assert shape.is_function_pointer() is function_pointer, shape
    assert shape.is_variable_length() is variable_length, shape


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("int", {"int"}),
        ("unsigned int", {"unsigned", "int"}),
        ("long", {"long"}),
        ("unsigned long long", {"unsigned", "long_long"}),
        ("long double", {"long_double"}),
        ("_Complex double", {"complex", "double"}),
        ("signed char", {"signed", "char"}),
        ("const unsigned char *restrict", {"unsigned", "char"}),
        ("_Bool", {"bool"}),
        ("bool", {"bool"}),
        ("double[3][n]", {"double"}),
        ("int (void)", {"int", "void"}),
        ("float (*)(double, char)", {"float", "double", "char"}),
        # Two `long` types, not one `long long`.
        ("long (*)(long)", {"long"}),
        ("void (*(*)(int))(void)", {"void", "int"}),
        ("char *(*)(const char *, ...)", {"char"}),
        ("size_t", {"size_t"}),
        ("const size_t *", {"size_t"}),
        ("struct point", set()),
        ("struct point *", set()),
        ("union number[4]", set()),
        ("enum colour", set()),
        ("struct (unnamed struct at main.c:3:9)", set()),
        ("struct (unnamed struct at main.c:3:9) *", set()),
        ("typeof(x) *", set()),
        ("", set()),
    ],
)
def test_type_names(supervisor: ModuleType, text: str, names: set[str]) -> None:
    assert supervisor.analysis.type_names(text) == names


# -- the text scan ----------------------------------------------------------------------


def test_strip_comments_keeps_literals_and_lines(supervisor: ModuleType) -> None:
    text = 'int a; /* one\ntwo */ int b; // three\n"/* s */" \'/\' "\\"//"'
    stripped = supervisor.analysis.strip_comments(text)
    assert len(stripped) == len(text)
    assert stripped.count("\n") == text.count("\n")
    assert stripped.split() == ["int", "a;", "int", "b;", '"/*', "s", '*/"', "'/'", '"\\"//"']


def test_spliced_line_comment_continues(supervisor: ModuleType) -> None:
    stripped = supervisor.analysis.strip_comments("// a \\\n#define X\nint y;")
    assert stripped.split() == ["int", "y;"]


def test_scan_directives(supervisor: ModuleType) -> None:
    source = "\n".join(
        [
            "#include <stdio.h>",  # 1
            '  #  include "local.h"',  # 2
            "#include <stdio.h>",  # 3: a repeat
            "%:include <iso646.h>",  # 4: digraph
            "#define A 1",  # 5
            "#define LONG(x) \\",  # 6
            "    ((x) + 1)",  # 7
            "#include HEADER_NAME",  # 8: computed
            "/* #define HIDDEN */",  # 9
            "// #include <hidden.h>",  # 10
            "#if 0",  # 11
            "#  define INACTIVE",  # 12: still written by the user
            "#endif",  # 13
            "#includes_nothing",  # 14: another directive name
            "int x; #define NOT_A_DIRECTIVE",  # 15
            "/* a comment */ #define AFTER_COMMENT 1",  # 16
        ]
    )
    directives = supervisor.analysis.scan_directives(source)
    assert directives.includes == ["stdio.h", "local.h", "iso646.h"]
    assert directives.macro_lines == [5, 6, 12, 16]
    assert directives.computed_include_lines == [8]


# -- replaying clang's delta-encoded locations ------------------------------------------


def _loc(offset: int, **fields: Any) -> dict[str, Any]:
    return {"offset": offset, **fields, "col": 1, "tokLen": 1}


def _macro(spelling: dict[str, Any], expansion: dict[str, Any]) -> dict[str, Any]:
    return {"spellingLoc": spelling, "expansionLoc": expansion}


def _node(node_id: str, kind: str, begin: Any, end: Any, **rest: Any) -> dict[str, Any]:
    return {"id": node_id, "kind": kind, "range": {"begin": begin, "end": end}, **rest}


SYNTHETIC_AST: dict[str, Any] = {
    "id": "0x1",
    "kind": "TranslationUnitDecl",
    "loc": {},
    "range": {"begin": {}, "end": {}},
    "inner": [
        # Built-in declarations have invalid locations, printed as {}.
        {
            "id": "0x2",
            "kind": "TypedefDecl",
            "loc": {},
            "range": {"begin": {}, "end": {}},
            "isImplicit": True,
            "name": "__int128_t",
        },
        # From a system header: sets the state to x.h:10 and does not count.
        {
            **_node("0x10", "TypedefDecl", _loc(188, col=1), _loc(200)),
            "loc": _loc(200, file="/usr/include/x.h", line=10, includedFrom={"file": "main.c"}),
            "name": "real",
            "type": {"qualType": "double"},
        },
        # main.c:2. `includedFrom` above is not state: the file comes from `file` only.
        {
            **_node("0x11", "TypedefDecl", _loc(18), _loc(30)),
            "loc": _loc(30, file="main.c", line=2),
            "name": "word",
            "type": {"qualType": "unsigned long"},
        },
        {
            # main.c:4, with no `file` key: the file is still main.c. Its return type is
            # the header's typedef, which the file did not define; `word` it did.
            **_node("0x20", "FunctionDecl", _loc(41), _loc(140, line=9)),
            "loc": _loc(45, line=4),
            "name": "main",
            "type": {"qualType": "real (word)"},
            "inner": [
                _node(
                    "0x21",
                    "CompoundStmt",
                    _loc(56, line=4),
                    _loc(140, line=9),
                    inner=[
                        # A for loop without init and condition variable; it ends on
                        # line 7, which leaves the state at line 7.
                        _node(
                            "0x30",
                            "ForStmt",
                            _loc(62, line=5),
                            _loc(120, line=7),
                            inner=[
                                {},
                                {},
                                # A condition from a header macro, used on line 5: it
                                # does not count, but its locations move the state.
                                _node(
                                    "0x31",
                                    "BinaryOperator",
                                    _macro(
                                        _loc(300, file="/usr/include/x.h", line=20),
                                        _loc(67, file="main.c", line=5),
                                    ),
                                    _macro(
                                        _loc(304, file="/usr/include/x.h"),
                                        _loc(67, file="main.c"),
                                    ),
                                    opcode="<",
                                ),
                                {},
                                _node(
                                    "0x40",
                                    "CompoundStmt",
                                    _loc(80),
                                    _loc(120, line=7),
                                    inner=[
                                        # No `line`: still line 7 from the range above.
                                        _node("0x43", "ContinueStmt", _loc(82), _loc(82)),
                                        # From a macro defined on line 1 of main.c and
                                        # used on line 6: counts on line 1.
                                        _node(
                                            "0x41",
                                            "BinaryOperator",
                                            _macro(_loc(17, line=1), _loc(90, line=6)),
                                            _macro(_loc(24, line=1), _loc(90, line=6)),
                                            opcode="*",
                                        ),
                                        # No `line`: line 6, from the expansion above.
                                        _node("0x42", "BreakStmt", _loc(100), _loc(100)),
                                        # The same node printed twice counts once.
                                        _node("0x42", "BreakStmt", _loc(100), _loc(100)),
                                    ],
                                ),
                            ],
                        ),
                    ],
                ),
            ],
        },
    ],
}


def test_location_replay(supervisor: ModuleType) -> None:
    facts = supervisor.analysis.source_facts(SYNTHETIC_AST, "main.c", b" " * 200)
    assert facts == {
        "constructs": {
            "break": [6],
            "continue": [7],
            "for": [5],
            "function_def": [4],
            "op:*": [1],
            "typedef": [2],
        },
        "types": {"long": [2], "real": [4], "unsigned": [2]},
        "calls": {},
        "includes": [],
        "functions": [{"name": "main", "line": 4, "calls": []}],
    }
    models.SourceFacts.model_validate(facts)


# -- the job ----------------------------------------------------------------------------


def _parse(supervisor: ModuleType, job: Job) -> Any:
    return supervisor.job.parse_job(json.loads(job.model_dump_json()))


def test_defaults_match_the_contract(supervisor: ModuleType) -> None:
    sv = supervisor.job
    assert dataclasses.asdict(sv.Limits()) == Limits().model_dump()
    assert dataclasses.asdict(sv.Analysis(file="a.c")) == Analysis(file="a.c").model_dump()
    assert dataclasses.asdict(sv.Build(sources=["a.c"])) == Build(sources=["a.c"]).model_dump()
    assert dataclasses.asdict(sv.TestCase(id="t")) == TestCase(id="t").model_dump()
    minimal = Job(files={"a.c": ""})
    parsed = _parse(supervisor, minimal)
    expected = minimal.model_dump()
    del expected["version"]
    assert dataclasses.asdict(parsed) == expected


def test_full_job_is_parsed_exactly(supervisor: ModuleType) -> None:
    job = Job(
        files={"main.c": "int main(void) { return 0; }\n", "util.h": "\0 is fine in a file"},
        analysis=Analysis(file="main.c", flags=["-std=c11"]),
        build=Build(
            compiler="clang",
            sources=["main.c"],
            flags=["-O1"],
            link_flags=[],
            timeout_ms=60_000,
        ),
        tests=[TestCase(id="a", stdin=bytes(range(256)), args=["x", ""]), TestCase(id="b")],
        limits=Limits(
            cpu_time_ms=60_000,
            wall_time_ms=120_000,
            memory_kb=1,
            output_bytes=8 * 1024 * 1024,
            stack_kb=1,
            file_size_kb=1,
        ),
        run_env={"ASAN_OPTIONS": "a=1:b=2", "EMPTY": ""},
        count_instructions=True,
    )
    parsed = _parse(supervisor, job)
    expected = job.model_dump()
    del expected["version"]
    assert dataclasses.asdict(parsed) == expected


def test_both_base64_alphabets_are_accepted(supervisor: ModuleType) -> None:
    data = b"\xfb\xff\xbf" * 3 + b"z"
    decode = supervisor.job._decode_base64
    assert decode(base64.urlsafe_b64encode(data).decode(), "x") == data
    assert decode(base64.standard_b64encode(data).decode(), "x") == data
    assert decode(base64.urlsafe_b64encode(data).decode().rstrip("="), "x") == data
    with pytest.raises(supervisor.job.JobError):
        decode("not base64!", "x")


@pytest.mark.parametrize(
    "name", ["", ".", "..", ".hidden", "../x", "a/b", "/abs", "nul\0.c", "é" * 128]
)
def test_file_names_must_be_plain(supervisor: ModuleType, name: str) -> None:
    with pytest.raises(supervisor.job.JobError):
        supervisor.job.check_file_name(name, "files")


@pytest.mark.parametrize("name", ["main.c", "a b.c", "UPPER.H", "x" * 255, "файл.c", "-o"])
def test_plain_file_names_are_accepted(supervisor: ModuleType, name: str) -> None:
    assert supervisor.job.check_file_name(name, "files") == name


# -- the two sides agree ----------------------------------------------------------------


def test_vocabulary_matches_the_contract(supervisor: ModuleType) -> None:
    analysis = supervisor.analysis
    produced = (
        set(analysis.SIMPLE_CONSTRUCTS.values())
        | set(analysis.OTHER_CONSTRUCTS)
        | set(analysis.UNARY_NAMES.values())
    )
    for name in produced:
        assert models.is_known_construct(name), name
    assert set(analysis.BINARY_OPCODES) == set(models.BINARY_OPCODES)
    unary = {name[3:] for name in analysis.UNARY_NAMES.values() if name.startswith("op:")}
    assert unary == set(models.UNARY_OPCODES)
    assert set(analysis.BUILTIN_TYPES) == set(models.BUILTIN_TYPES)
    # Every construct of the contract can be produced.
    assert produced >= models.CONSTRUCTS


def test_constants_match_the_host(supervisor: ModuleType) -> None:
    main = supervisor.main
    assert supervisor.job.PROTOCOL_VERSION == main.PROTOCOL_VERSION == models.PROTOCOL_VERSION
    assert main.ANALYSIS_TIMEOUT_MS == docker.ANALYSIS_TIMEOUT_MS
    assert main.VALGRIND_TIMEOUT_BASE_MS == docker.VALGRIND_TIMEOUT_BASE_MS
    assert main.VALGRIND_TIMEOUT_FACTOR == docker.VALGRIND_TIMEOUT_FACTOR
    assert SandboxSettings().max_job_bytes <= main.MAX_JOB_BYTES


def test_identity_matches_the_image() -> None:
    dockerfile = (IMAGE_DIR / "Dockerfile").read_text()
    uid = re.search(r"^ARG SANDBOX_UID=(\d+)$", dockerfile, re.M)
    gid = re.search(r"^ARG SANDBOX_GID=(\d+)$", dockerfile, re.M)
    assert uid is not None
    assert int(uid.group(1)) == docker.SANDBOX_UID
    assert gid is not None
    assert int(gid.group(1)) == docker.SANDBOX_GID
    assert "\nUSER ${SANDBOX_UID}:${SANDBOX_GID}\n" in dockerfile
    # PID 1 must be the supervisor itself: exec form, no init wrapper.
    entrypoint = re.search(r"^ENTRYPOINT (\[.*\])$", dockerfile, re.M)
    assert entrypoint is not None
    assert json.loads(entrypoint.group(1))[-1] == "/opt/clern/supervisor.py"


def test_kill_everything_refuses_outside_pid_1(supervisor: ModuleType) -> None:
    # A guard against ever running `kill(-1, SIGKILL)` on a developer's machine.
    with pytest.raises(RuntimeError):
        supervisor.process.kill_everything()
