"""Wire contract between the runner (host) and the supervisor (inside the sandbox container).

The runner serialises one `Job` to JSON and writes it to the container's stdin.
The supervisor writes exactly one `Report` as JSON to stdout and exits with code 0.

The supervisor is stdlib-only Python and does not import this module. This file is the
source of truth: whatever the supervisor prints must validate against `Report`
(`Report.model_validate_json`), and it must accept what `Job.model_dump_json` produces.

The supervisor is deliberately dumb. It never sees expected outputs and never decides
whether an answer is right: it analyses, compiles, runs and measures. Verdicts are the
judge's job, on the host.
"""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROTOCOL_VERSION = 2


class _Model(BaseModel):
    # `bytes` fields are raw bytes in Python and base64 strings in JSON. Pydantic writes
    # the URL-safe alphabet (`-` and `_`) and reads both alphabets, so the supervisor must
    # decode with `base64.urlsafe_b64decode` and should encode with `urlsafe_b64encode`.
    model_config = ConfigDict(extra="forbid", ser_json_bytes="base64", val_json_bytes="base64")


# --------------------------------------------------------------------------------------
# Job: host -> supervisor
# --------------------------------------------------------------------------------------


class Limits(_Model):
    """Limits applied to every single test run.

    The host scales these itself when a build is known to be slower or hungrier
    (sanitizers, valgrind); the supervisor applies them literally.
    """

    cpu_time_ms: int = Field(default=1000, gt=0, le=60_000)
    """User + system CPU time. Exceeding it gives `RunStatus.TIME_LIMIT`."""

    wall_time_ms: int = Field(default=3000, gt=0, le=120_000)
    """Real time. The process tree is killed when it runs out (`TIME_LIMIT`)."""

    memory_kb: int = Field(default=65_536, gt=0)
    """Peak resident set size. Exceeding it, or being OOM-killed, gives `MEMORY_LIMIT`."""

    output_bytes: int = Field(default=65_536, gt=0, le=8 * 1024 * 1024)
    """Cap for stdout and, separately, for stderr. Exceeding either gives `OUTPUT_LIMIT`."""

    stack_kb: int = Field(default=8192, gt=0)
    file_size_kb: int = Field(default=16_384, gt=0)
    """Largest file the program may create (RLIMIT_FSIZE)."""


class Analysis(_Model):
    """Ask the supervisor to extract `SourceFacts` from one source file with clang."""

    file: str
    """Name of a file from `Job.files`."""
    flags: list[str] = Field(default_factory=lambda: ["-std=c99"])


class Build(_Model):
    compiler: Literal["gcc", "clang"] = "gcc"
    sources: list[str] = Field(min_length=1)
    """Translation units to compile, names from `Job.files`."""
    flags: list[str] = Field(default_factory=list)
    """Placed before the sources, e.g. `-std=c99 -Wall -Wextra -pedantic -O2`."""
    link_flags: list[str] = Field(default_factory=lambda: ["-lm"])
    """Placed after the sources."""
    timeout_ms: int = Field(default=10_000, gt=0, le=60_000)


class TestCase(_Model):
    __test__ = False  # not a pytest class

    id: str
    stdin: bytes = b""
    args: list[str] = Field(default_factory=list)


class Job(_Model):
    version: int = PROTOCOL_VERSION
    files: dict[str, str] = Field(min_length=1)
    """File name -> text. Plain names only: no directories, no leading dot."""
    analysis: Analysis | None = None
    build: Build | None = None
    """None means analysis only: nothing is compiled or run."""
    tests: list[TestCase] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)
    run_env: dict[str, str] = Field(default_factory=dict)
    """Extra environment for test runs, e.g. ASAN_OPTIONS. The base environment is minimal."""
    count_instructions: bool = False
    """Also run every test under valgrind and report the number of executed instructions."""

    @field_validator("files")
    @classmethod
    def _plain_file_names(cls, files: dict[str, str]) -> dict[str, str]:
        for name in files:
            if not name or len(name) > 255 or name.startswith(".") or "/" in name or "\x00" in name:
                raise ValueError(f"not a plain file name: {name!r}")
        return files


# --------------------------------------------------------------------------------------
# Report: supervisor -> host
# --------------------------------------------------------------------------------------


class FunctionFacts(_Model):
    name: str
    line: int
    calls: list[str]
    """Distinct functions referenced inside the body (called or address taken), sorted."""


class SourceFacts(_Model):
    """What the analysed file contains, counted only for code spelled in that file.

    A node counts when its spelling location is in the analysed file. Code that comes from
    a macro defined in a header (`assert`, `getc`, ...) is not counted; code that comes
    from a macro defined in the analysed file is.

    Every list of lines has one entry per occurrence, sorted ascending, 1-based.
    """

    constructs: dict[str, list[int]]
    """Construct name (see CONSTRUCTS and the `op:` family) -> lines where it occurs."""

    types: dict[str, list[int]] = Field(default_factory=dict)
    """Type name -> lines of the declarations (variables, parameters, fields, function
    return types), typedefs, casts, compound literals and `sizeof(type)` that name it.

    A built-in type is named by its parts (see BUILTIN_TYPES): `unsigned long long` is
    `unsigned` and `long_long`. Any other name is a typedef that the file did not define
    itself (`size_t`); a typedef of the file stands for the types it was made of.
    `struct`, `union` and `enum` types are not here. One entry per node and name.
    Facts stored before protocol version 2 have no types."""

    calls: dict[str, list[int]]
    """Function name -> lines where it is referenced (called or address taken)."""

    includes: list[str]
    """Headers included directly by the file, as written, without <> or quotes."""

    functions: list[FunctionFacts]
    """Functions defined (with a body) in the file, in source order."""


class AnalysisResult(_Model):
    ok: bool
    facts: SourceFacts | None = None
    error: str = ""
    """Why facts are missing, usually clang's diagnostics for code that does not parse."""


class CompileResult(_Model):
    ok: bool
    exit_code: int | None = None
    timed_out: bool = False
    duration_ms: float
    output: str
    """Compiler diagnostics (stdout + stderr), truncated, invalid UTF-8 replaced."""
    output_truncated: bool = False
    binary_size: int | None = None


class RunStatus(StrEnum):
    EXITED = "exited"
    """Terminated by itself, with any exit code."""
    SIGNALED = "signaled"
    """Killed by a signal that is not a limit: SIGSEGV, SIGABRT, SIGFPE, ..."""
    TIME_LIMIT = "time_limit"
    MEMORY_LIMIT = "memory_limit"
    OUTPUT_LIMIT = "output_limit"


class TestResult(_Model):
    __test__ = False  # not a pytest class

    id: str
    status: RunStatus
    exit_code: int | None = None
    """Set when status is EXITED."""
    signal: int | None = None
    """Set when status is SIGNALED."""
    cpu_time_ms: float
    wall_time_ms: float
    max_rss_kb: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    instructions: int | None = None
    """Executed instructions under valgrind; None when not requested or unavailable."""


class Report(_Model):
    version: int = PROTOCOL_VERSION
    analysis: AnalysisResult | None = None
    """None when the job did not ask for analysis."""
    compile: CompileResult | None = None
    """None when the job had no build."""
    tests: list[TestResult] = Field(default_factory=list)
    """Same order as `Job.tests`. Empty when there was no build or it failed."""
    error: str | None = None
    """Supervisor-level failure (malformed job, internal exception). Other fields may be partial."""


# --------------------------------------------------------------------------------------
# Vocabulary of SourceFacts.constructs
# --------------------------------------------------------------------------------------

CONSTRUCTS: frozenset[str] = frozenset(
    {
        # control flow                      clang node
        "if",  #                            IfStmt
        "switch",  #                        SwitchStmt
        "ternary",  #                       ConditionalOperator, BinaryConditionalOperator
        "for",  #                           ForStmt
        "while",  #                         WhileStmt
        "do_while",  #                      DoStmt
        "goto",  #                          GotoStmt, IndirectGotoStmt
        "label",  #                         LabelStmt
        "break",  #                         BreakStmt
        "continue",  #                      ContinueStmt
        # expressions
        "subscript",  #                     ArraySubscriptExpr
        "deref",  #                         UnaryOperator *
        "address_of",  #                    UnaryOperator &
        "member",  #                        MemberExpr with .
        "arrow",  #                         MemberExpr with ->
        "cast",  #                          CStyleCastExpr
        "sizeof",  #                        UnaryExprOrTypeTraitExpr sizeof
        "indirect_call",  #                 CallExpr whose callee is not a function name
        "compound_literal",  #              CompoundLiteralExpr
        "string_literal",  #                StringLiteral
        "char_literal",  #                  CharacterLiteral
        "float_literal",  #                 FloatingLiteral
        # declarations
        "function_def",  #                  FunctionDecl with a body (main included)
        "global_var",  #                    VarDecl at file scope
        "static_var",  #                    VarDecl with static storage inside a function
        "array_decl",  #                    variable, parameter or field of array type
        "pointer_decl",  #                  variable, parameter or field of pointer type
        "function_pointer_decl",  #         ... of pointer-to-function type (not also pointer_decl)
        "vla",  #                           variable-length array
        "struct_decl",  #                   RecordDecl struct
        "union_decl",  #                    RecordDecl union
        "enum_decl",  #                     EnumDecl
        "typedef",  #                       TypedefDecl
        # preprocessor (text scan of the file, comments removed)
        "macro_def",  #                     #define
        "computed_include",  #              #include that is not <...> or "..."
    }
)

BINARY_OPCODES: frozenset[str] = frozenset(
    {
        *("+", "-", "*", "/", "%", "<<", ">>", "&", "|", "^"),
        *("<", ">", "<=", ">=", "==", "!=", "&&", "||", "=", ","),
        *("+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "|=", "^="),
    }
)
"""BinaryOperator and CompoundAssignOperator are reported as `op:<opcode>`."""

UNARY_OPCODES: frozenset[str] = frozenset({"++", "--", "!", "~", "neg", "pos"})
"""UnaryOperator is reported as `op:<name>`: prefix and postfix `++`/`--` are not told
apart, unary minus is `op:neg`, unary plus is `op:pos`. Unary `*` and `&` are the
constructs `deref` and `address_of`, not operators."""


BUILTIN_TYPES: frozenset[str] = frozenset(
    {
        # as clang prints the type          reported as
        "int",  #                           int, unsigned int
        "char",  #                          char, signed char, unsigned char
        "short",  #                         short, unsigned short
        "long",  #                          long, unsigned long
        "long_long",  #                     long long, unsigned long long
        "float",  #                         float
        "double",  #                        double
        "long_double",  #                   long double
        "bool",  #                          _Bool (`bool` of stdbool.h)
        "void",  #                          void, `void *`; not the list in `main(void)`
        "unsigned",  #                      any unsigned type, with the type it modifies
        "signed",  #                        signed char
        "complex",  #                       _Complex, with the type it modifies
    }
)
"""Names of built-in types in `SourceFacts.types`. Clang prints the canonical spelling,
so `unsigned x` is `unsigned` and `int`, `long int x` is `long`, `signed int x` is `int`."""


def is_known_construct(name: str) -> bool:
    """True when `name` is a valid key of `SourceFacts.constructs`."""
    if name in CONSTRUCTS:
        return True
    if name.startswith("op:"):
        op = name[3:]
        return op in BINARY_OPCODES or op in UNARY_OPCODES
    return False
