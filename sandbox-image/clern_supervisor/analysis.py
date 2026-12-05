"""Extracting `SourceFacts` from clang's JSON AST and from the source text.

Only code spelled in the analysed file counts. Clang's JSON dumper delta-encodes
locations: a location object carries `file` (and `line`) only when they differ from
the previously *printed* location, in document order. Macro locations are printed as
`{"spellingLoc": {...}, "expansionLoc": {...}}` and both halves update the same running
state. The walker below therefore visits every key of every node in document order
(`json.loads` preserves it) and replays that state; it must see every location clang
printed, including those of nodes it does not count.

Which location decides whether a node "is in the file":

* declarations: their `loc` (the name);
* nodes whose own token comes last (postfix `++`/`--`, `a[i]`, `s.m`, `f(x)`): the end
  of their range;
* binary and conditional operators, whose own token is in the middle and not in the
  JSON: the beginning of their range if that is in the file, otherwise the end. So
  `isdigit(c) ? a : b` counts (it starts with a header macro but the user wrote `?:`),
  while the conditional inside `assert` does not (it starts and ends in the header);
* everything else: the beginning of its range.

The line reported is the spelling line of that location in the analysed file (for
code from a macro defined in the file, the line of the `#define`).

Types are reported apart from constructs, by name, for every declaration, `typedef`,
cast, compound literal and `sizeof(type)` spelled in the file (`type_names`).

The vocabulary mirrors `CONSTRUCTS`, `BINARY_OPCODES`, `UNARY_OPCODES` and `BUILTIN_TYPES`
in `clern/sandbox/models.py`; a host-side test checks that every name used here is known.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------

SIMPLE_CONSTRUCTS: dict[str, str] = {
    "IfStmt": "if",
    "SwitchStmt": "switch",
    "ConditionalOperator": "ternary",
    "BinaryConditionalOperator": "ternary",
    "ForStmt": "for",
    "WhileStmt": "while",
    "DoStmt": "do_while",
    "GotoStmt": "goto",
    "IndirectGotoStmt": "goto",
    "LabelStmt": "label",
    "BreakStmt": "break",
    "ContinueStmt": "continue",
    "ArraySubscriptExpr": "subscript",
    "CStyleCastExpr": "cast",
    "CompoundLiteralExpr": "compound_literal",
    "StringLiteral": "string_literal",
    "CharacterLiteral": "char_literal",
    "FloatingLiteral": "float_literal",
    "EnumDecl": "enum_decl",
    "TypedefDecl": "typedef",
}
"""Node kinds that map to a construct unconditionally."""

BINARY_OPCODES: frozenset[str] = frozenset(
    {
        *("+", "-", "*", "/", "%", "<<", ">>", "&", "|", "^"),
        *("<", ">", "<=", ">=", "==", "!=", "&&", "||", "=", ","),
        *("+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "|=", "^="),
    }
)

UNARY_NAMES: dict[str, str] = {
    "++": "op:++",
    "--": "op:--",
    "!": "op:!",
    "~": "op:~",
    "-": "op:neg",
    "+": "op:pos",
    "*": "deref",
    "&": "address_of",
}

OTHER_CONSTRUCTS: frozenset[str] = frozenset(
    {
        "member",
        "arrow",
        "sizeof",
        "indirect_call",
        "function_def",
        "global_var",
        "static_var",
        "array_decl",
        "pointer_decl",
        "function_pointer_decl",
        "vla",
        "struct_decl",
        "union_decl",
        "macro_def",
        "computed_include",
    }
)
"""Constructs produced by special-cased code below (for the vocabulary test)."""

_END_LOCATED = frozenset({"ArraySubscriptExpr", "MemberExpr", "CallExpr"})
_MIDDLE_LOCATED = frozenset(
    {
        "BinaryOperator",
        "CompoundAssignOperator",
        "ConditionalOperator",
        "BinaryConditionalOperator",
    }
)
_TYPED_DECLS = frozenset({"VarDecl", "ParmVarDecl", "FieldDecl"})
_TYPE_BEARERS = _TYPED_DECLS | {"TypedefDecl", "CStyleCastExpr", "CompoundLiteralExpr"}
"""Nodes whose `type` is a type the user wrote."""
_TRANSPARENT_CALLEE = frozenset({"ImplicitCastExpr", "ParenExpr"})


# --------------------------------------------------------------------------------------
# Types as printed by clang
# --------------------------------------------------------------------------------------

_PAREN_KEYWORDS = frozenset(
    {
        "_Atomic",
        "typeof",
        "typeof_unqual",
        "__typeof",
        "__typeof__",
        "__attribute__",
        "__attribute",
        "_Alignas",
        "__declspec",
    }
)
_TAG_KEYWORDS = frozenset({"struct", "union", "enum"})
_TOKEN = re.compile(r"\s*(?:([A-Za-z_][A-Za-z_0-9]*)|(\.\.\.)|(.))")


def _skip_group(text: str, start: int, open_char: str, close_char: str) -> int:
    """Index just past the bracket group that opens at `text[start]`."""
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def _type_tokens(text: str) -> list[str]:
    """Tokens of a printed C type; bracket groups and `kw(...)` groups are one token."""
    tokens: list[str] = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None or match.end() == position:
            break
        word, _ellipsis, char = match.groups()
        position = match.end()
        if word is not None:
            following = text[position:].lstrip()
            follows_paren = following.startswith("(")
            if follows_paren and (
                word in _PAREN_KEYWORDS or (word in _TAG_KEYWORDS and _is_anonymous(following))
            ):
                group_start = text.index("(", position)
                position = _skip_group(text, group_start, "(", ")")
                word = word + "(...)"
            tokens.append(word)
        elif char == "[":
            end = _skip_group(text, position - 1, "[", "]")
            tokens.append(text[position - 1 : end])
            position = end
        elif char is not None:
            tokens.append(char)
    return tokens


def _is_anonymous(following: str) -> bool:
    """`struct (unnamed struct at f.c:3:9)` / `(anonymous ...)` names."""
    return following.startswith(("(unnamed", "(anonymous"))


@dataclass(frozen=True)
class TypeShape:
    """The outer layers of a type: e.g. `int (*)[n]` is pointer -> array(n) -> int."""

    layers: tuple[tuple[str, str], ...]
    """(kind, detail) from the outside in; kind is pointer, array or function. For an
    array, detail is the text between the brackets."""

    @property
    def top(self) -> str | None:
        return self.layers[0][0] if self.layers else None

    def is_function_pointer(self) -> bool:
        return (
            len(self.layers) >= 2
            and self.layers[0][0] == "pointer"
            and (self.layers[1][0] == "function")
        )

    def is_variable_length(self) -> bool:
        """An array whose (outer or nested) dimension is not a constant."""
        for kind, detail in self.layers:
            if kind != "array":
                return False
            size = detail.strip()
            if size and not size.isdigit():
                return True
        return False


def _is_word(token: str) -> bool:
    return token[:1].isalpha() or token[:1] == "_"


def _parse_declarator(tokens: list[str], index: int) -> tuple[list[tuple[str, str]], int]:
    """Parse an abstract declarator; return its layers (outside in) and the next index."""
    pointers = 0
    while index < len(tokens) and (tokens[index] in ("*", "^") or _is_word(tokens[index])):
        if tokens[index] in ("*", "^"):
            pointers += 1
        index += 1  # qualifiers such as const, restrict, _Nonnull are skipped
    inner: list[tuple[str, str]] = []
    if index + 1 < len(tokens) and tokens[index] == "(" and tokens[index + 1] in ("*", "^", "("):
        inner, index = _parse_declarator(tokens, index + 1)
        if index < len(tokens) and tokens[index] == ")":
            index += 1
    suffixes: list[tuple[str, str]] = []
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("["):
            suffixes.append(("array", token[1:-1]))
            index += 1
        elif token == "(":
            depth = 0
            while index < len(tokens):
                if tokens[index] == "(":
                    depth += 1
                elif tokens[index] == ")":
                    depth -= 1
                    if depth == 0:
                        index += 1
                        break
                index += 1
            suffixes.append(("function", ""))
        else:
            break
    return inner + suffixes + [("pointer", "")] * pointers, index


def type_shape(type_text: str) -> TypeShape:
    """Classify a type string as clang prints it (`int (*)(int)`, `char *[3]`, ...)."""
    tokens = _type_tokens(type_text)
    start = 0
    while start < len(tokens) and not (
        tokens[start] in ("*", "^", "(") or tokens[start].startswith("[")
    ):
        start += 1
    layers, _ = _parse_declarator(tokens, start)
    return TypeShape(tuple(layers))


# --------------------------------------------------------------------------------------
# Type names
# --------------------------------------------------------------------------------------

TYPE_KEYWORDS: dict[str, str] = {
    "int": "int",
    "char": "char",
    "short": "short",
    "float": "float",
    "double": "double",
    "void": "void",
    "unsigned": "unsigned",
    "signed": "signed",
    "_Bool": "bool",
    "bool": "bool",
    "_Complex": "complex",
}
"""Keyword as clang prints it -> the name it is reported under. `long` is not here: it
is `long`, `long_long` or `long_double`, depending on its neighbours."""

BUILTIN_TYPES: frozenset[str] = frozenset(
    {*TYPE_KEYWORDS.values(), "long", "long_long", "long_double"}
)
"""Every name a built-in type is reported under (for the vocabulary test)."""

_QUALIFIERS = frozenset(
    {
        "const",
        "volatile",
        "restrict",
        "__restrict",
        "__restrict__",
        "_Atomic",
        "_Nonnull",
        "_Nullable",
        "_Null_unspecified",
        "__unaligned",
    }
)


def _specifier_names(words: list[str]) -> set[str]:
    """Names for one run of specifier words, e.g. `unsigned`, `long`, `long`."""
    names = {TYPE_KEYWORDS.get(word, word) for word in words if word != "long"}
    longs = words.count("long")
    if longs and "double" in names:
        names.remove("double")
        names.add("long_double")
    elif longs:
        names.add("long_long" if longs > 1 else "long")
    return names


def type_names(type_text: str) -> set[str]:
    """Names of the types that a type printed by clang mentions.

    A built-in type is named by its parts: `unsigned long long` is `unsigned` and
    `long_long`, `long double` is `long_double`, `_Bool` is `bool`. Clang prints
    `unsigned` as `unsigned int` and `long int` as `long`, so that is what is reported.
    Any other word is a typedef name (`size_t`) and is reported as it is. Qualifiers and
    `struct`, `union` and `enum` types are not reported; pointer, array and function
    types report what they are made of, parameters included.
    """
    names: set[str] = set()
    run: list[str] = []
    after_tag = False
    for token in [*_type_tokens(type_text), ""]:
        if token.endswith("(...)"):
            continue  # typeof(...), __attribute__((...)), an unnamed struct
        if _is_word(token):
            if after_tag:
                after_tag = False  # the tag itself
            elif token in _TAG_KEYWORDS:
                after_tag = True
            elif token not in _QUALIFIERS:
                run.append(token)
            continue
        after_tag = False
        names |= _specifier_names(run)
        run = []
    return names


# --------------------------------------------------------------------------------------
# Preprocessor directives (text scan)
# --------------------------------------------------------------------------------------

_DIRECTIVE = re.compile(r"^[ \t\f\v]*(?:#|%:|\?\?=)[ \t\f\v]*([A-Za-z_]+)\b[ \t\f\v]*(.*)$", re.S)


def strip_comments(text: str) -> str:
    """Replace comments by spaces, keeping newlines and string/char literals intact."""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        pair = text[index : index + 2]
        if pair == "//":
            index += 2
            out.append("  ")
            while index < length and text[index] != "\n":
                if text[index] == "\\" and text.startswith("\n", index + 1):
                    out.append(" \n")  # a spliced line comment continues
                    index += 2
                    continue
                out.append(" ")
                index += 1
        elif pair == "/*":
            end = text.find("*/", index + 2)
            end = length if end < 0 else end + 2
            out.append("".join("\n" if c == "\n" else " " for c in text[index:end]))
            index = end
        elif char in ('"', "'"):
            out.append(char)
            index += 1
            while index < length and text[index] not in (char, "\n"):
                if text[index] == "\\" and index + 1 < length:
                    out.append(text[index : index + 2])
                    index += 2
                    continue
                out.append(text[index])
                index += 1
            if index < length and text[index] == char:
                out.append(char)
                index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _logical_lines(text: str) -> Iterator[tuple[int, str]]:
    """(first physical line number, text) of each line after joining `\\` splices."""
    lines = text.split("\n")
    number = 0
    while number < len(lines):
        first = number + 1
        line = lines[number]
        while line.endswith("\\") and number + 1 < len(lines):
            number += 1
            line = line[:-1] + lines[number]
        yield first, line
        number += 1


@dataclass
class Directives:
    includes: list[str] = field(default_factory=list)
    macro_lines: list[int] = field(default_factory=list)
    computed_include_lines: list[int] = field(default_factory=list)


def scan_directives(source: str) -> Directives:
    """`#include` and `#define` lines of the file (including inactive `#if` branches)."""
    result = Directives()
    for line_number, line in _logical_lines(strip_comments(source)):
        match = _DIRECTIVE.match(line)
        if match is None:
            continue
        name, rest = match.group(1), match.group(2).strip()
        if name == "define":
            result.macro_lines.append(line_number)
        elif name in ("include", "include_next", "import"):
            header = None
            if rest.startswith("<") and ">" in rest:
                header = rest[1 : rest.index(">")]
            elif rest.startswith('"') and '"' in rest[1:]:
                header = rest[1 : rest.index('"', 1)]
            if header is not None:
                if header not in result.includes:
                    result.includes.append(header)
            elif rest:
                result.computed_include_lines.append(line_number)
    return result


# --------------------------------------------------------------------------------------
# The AST walk
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Spot:
    file: str | None
    line: int | None
    offset: int
    length: int


class _LocationState:
    """Replays clang's delta-encoded location state."""

    def __init__(self) -> None:
        self.file: str | None = None
        self.line: int | None = None

    def bare(self, loc: object) -> _Spot | None:
        if not isinstance(loc, dict) or "offset" not in loc:
            return None  # an invalid location prints as {} and changes nothing
        file = loc.get("file")
        if isinstance(file, str):
            self.file = file
        line = loc.get("line")
        if isinstance(line, int):
            self.line = line
        offset = loc.get("offset")
        length = loc.get("tokLen")
        return _Spot(
            self.file,
            self.line,
            offset if isinstance(offset, int) else -1,
            length if isinstance(length, int) else 0,
        )

    def location(self, loc: object) -> _Spot | None:
        """Update the state from one location object; return its spelling spot."""
        if not isinstance(loc, dict):
            return None
        if "spellingLoc" not in loc and "expansionLoc" not in loc:
            return self.bare(loc)
        spelling: _Spot | None = None
        for key, value in loc.items():  # in the order clang printed them
            if key == "spellingLoc":
                spelling = self.bare(value)
            elif key == "expansionLoc":
                self.bare(value)
        return spelling


@dataclass
class _Frame:
    node: dict[str, Any]
    items: Iterator[tuple[str, Any]]
    parent: _Frame | None
    function: _Function | None
    """The function whose body we are in (for `functions[].calls`)."""
    in_function: bool
    loc: _Spot | None = None
    begin: _Spot | None = None
    end: _Spot | None = None
    classified: bool = False
    own_function: _Function | None = None


@dataclass
class _Function:
    name: str
    line: int
    calls: set[str] = field(default_factory=set)


@dataclass
class _ChildList:
    parent: _Frame
    children: Iterator[Any]


def _is_node_list(value: object) -> bool:
    """Is `value` a list of child nodes?

    A missing child prints as `{}` (a `for` without a condition variable has one), so
    a child list is any list of objects with at least one real node in it.
    """
    return (
        isinstance(value, list)
        and all(isinstance(item, dict) for item in value)
        and any("kind" in item for item in value)
    )


class _Collector:
    def __init__(self, file_name: str, source: bytes) -> None:
        self.file_name = file_name
        self.source = source
        self.state = _LocationState()
        self.seen: set[str] = set()
        self.constructs: dict[str, list[int]] = {}
        self.types: dict[str, list[int]] = {}
        self.own_typedefs: set[str] = set()
        self.calls: dict[str, list[int]] = {}
        self.functions: list[_Function] = []

    # -- walking ----------------------------------------------------------------------

    def walk(self, root: dict[str, Any]) -> None:
        stack: list[_Frame | _ChildList] = [self._frame(root, None)]
        while stack:
            top = stack[-1]
            if isinstance(top, _ChildList):
                child = next(top.children, None)
                if child is None:
                    stack.pop()
                else:
                    stack.append(self._frame(child, top.parent))
                continue
            item = next(top.items, None)
            if item is None:
                self._classify(top, None)
                stack.pop()
                continue
            key, value = item
            if key == "loc":
                top.loc = self.state.location(value)
            elif key == "range" and isinstance(value, dict):
                for part, spot in value.items():
                    location = self.state.location(spot)
                    if part == "begin":
                        top.begin = location
                    elif part == "end":
                        top.end = location
            elif _is_node_list(value):
                self._classify(top, value)
                stack.append(_ChildList(top, iter(value)))

    def _frame(self, node: dict[str, Any], parent: _Frame | None) -> _Frame:
        function = parent.function if parent else None
        in_function = parent.in_function if parent else False
        if parent is not None and parent.own_function is not None:
            in_function = True
            if node.get("kind") == "CompoundStmt":
                function = parent.own_function
        return _Frame(
            node=node,
            items=iter(node.items()),
            parent=parent,
            function=function,
            in_function=in_function,
        )

    # -- counting ---------------------------------------------------------------------

    def _in_file(self, spot: _Spot | None) -> bool:
        return spot is not None and spot.file == self.file_name and spot.line is not None

    def _spot(self, frame: _Frame, kind: str) -> _Spot | None:
        if kind.endswith("Decl"):
            return frame.loc
        if kind in _END_LOCATED or (
            kind == "UnaryOperator" and frame.node.get("isPostfix") is True
        ):
            return frame.end
        if kind in _MIDDLE_LOCATED:
            return frame.begin if self._in_file(frame.begin) else frame.end
        return frame.begin

    def _add(self, construct: str, line: int) -> None:
        self.constructs.setdefault(construct, []).append(line)

    def _classify(self, frame: _Frame, children: list[Any] | None) -> None:
        """Count a node once its own locations are known (before its children)."""
        if frame.classified:
            return
        frame.classified = True
        node = frame.node
        kind = node.get("kind")
        node_id = node.get("id")
        if not isinstance(kind, str) or node.get("isImplicit") is True:
            return
        if isinstance(node_id, str):
            # Some nodes are dumped twice (e.g. an OpaqueValueExpr's source); count once.
            if node_id in self.seen:
                return
            self.seen.add(node_id)
        spot = self._spot(frame, kind)
        if spot is None or not self._in_file(spot):
            return
        line = spot.line
        assert line is not None

        self._count_types(node, kind, line)
        construct = SIMPLE_CONSTRUCTS.get(kind)
        if construct is not None:
            if (
                kind == "StringLiteral"
                and frame.parent
                and (frame.parent.node.get("kind") == "PredefinedExpr")
            ):
                return  # the string behind __func__ is not a literal the user wrote
            self._add(construct, line)
            return

        if kind == "UnaryOperator":
            name = UNARY_NAMES.get(str(node.get("opcode")))
            if name is not None:
                self._add(name, line)
        elif kind in ("BinaryOperator", "CompoundAssignOperator"):
            opcode = node.get("opcode")
            if isinstance(opcode, str) and opcode in BINARY_OPCODES:
                self._add(f"op:{opcode}", line)
        elif kind == "MemberExpr":
            self._add("arrow" if node.get("isArrow") is True else "member", line)
        elif kind == "UnaryExprOrTypeTraitExpr":
            if node.get("name") == "sizeof":
                self._add("sizeof", line)
        elif kind == "CallExpr":
            if not _is_direct_call(children):
                self._add("indirect_call", line)
        elif kind == "DeclRefExpr":
            referenced = node.get("referencedDecl")
            if isinstance(referenced, dict) and referenced.get("kind") == "FunctionDecl":
                name = referenced.get("name")
                if isinstance(name, str) and name:
                    self.calls.setdefault(name, []).append(line)
                    if frame.function is not None:
                        frame.function.calls.add(name)
        elif kind == "FunctionDecl":
            has_body = children is not None and any(
                isinstance(child, dict) and child.get("kind") == "CompoundStmt"
                for child in children
            )
            name = node.get("name")
            if has_body and isinstance(name, str):
                self._add("function_def", line)
                function = _Function(name=name, line=line)
                self.functions.append(function)
                frame.own_function = function
        elif kind == "RecordDecl":
            if node.get("completeDefinition") is True:
                tag = node.get("tagUsed")
                if tag == "struct":
                    self._add("struct_decl", line)
                elif tag == "union":
                    self._add("union_decl", line)
        elif kind in _TYPED_DECLS:
            self._classify_declaration(frame, kind, spot, line)

    def _count_types(self, node: dict[str, Any], kind: str, line: int) -> None:
        """Report the types a declaration, cast, compound literal or `sizeof` names."""
        if kind in _TYPE_BEARERS:
            written = _written_type(node.get("type"))
        elif kind == "FunctionDecl":
            # Only the return type: the parameters are declarations of their own.
            written = _written_type(node.get("type")).partition("(")[0]
        elif kind == "UnaryExprOrTypeTraitExpr":
            written = _written_type(node.get("argType"))
        else:
            return
        for name in type_names(written) - self.own_typedefs:
            self.types.setdefault(name, []).append(line)
        if kind == "TypedefDecl" and isinstance(node.get("name"), str):
            # A typedef of the file stands for the types it was made of, counted above.
            self.own_typedefs.add(node["name"])

    def _classify_declaration(self, frame: _Frame, kind: str, spot: _Spot, line: int) -> None:
        node = frame.node
        if kind == "VarDecl":
            at_file_scope = frame.parent is not None and (
                frame.parent.node.get("kind") == "TranslationUnitDecl"
            )
            if at_file_scope:
                self._add("global_var", line)
            elif frame.in_function and node.get("storageClass") == "static":
                self._add("static_var", line)
        shape = type_shape(_declared_type(node))
        if shape.top == "array":
            self._add("array_decl", line)
            if shape.is_variable_length():
                self._add("vla", line)
        elif shape.is_function_pointer():
            self._add("function_pointer_decl", line)
        elif shape.top == "pointer":
            if kind == "ParmVarDecl" and self._written_as_array(spot):
                self._add("array_decl", line)  # `int a[]` is adjusted to `int *`
            else:
                self._add("pointer_decl", line)

    def _written_as_array(self, name: _Spot) -> bool:
        """Is the declarator name followed by `[` in the source (`int a[]`)?"""
        if name.offset < 0 or name.length <= 0:
            return False
        rest = self.source[name.offset + name.length : name.offset + name.length + 256]
        return rest.lstrip().startswith(b"[")


def _declared_type(node: dict[str, Any]) -> str:
    type_info = node.get("type")
    if not isinstance(type_info, dict):
        return ""
    for key in ("desugaredQualType", "qualType"):
        value = type_info.get(key)
        if isinstance(value, str):
            return value
    return ""


def _written_type(type_info: object) -> str:
    """The type as the user wrote it: typedef names are kept."""
    if isinstance(type_info, dict) and isinstance(type_info.get("qualType"), str):
        return str(type_info["qualType"])
    return ""


def _is_direct_call(children: list[Any] | None) -> bool:
    """Is the callee, after implicit casts and parentheses, a plain function name?"""
    if not children:
        return False
    callee = children[0]
    while isinstance(callee, dict) and callee.get("kind") in _TRANSPARENT_CALLEE:
        inner = callee.get("inner")
        callee = inner[0] if isinstance(inner, list) and inner else None
    if not isinstance(callee, dict) or callee.get("kind") != "DeclRefExpr":
        return False
    referenced = callee.get("referencedDecl")
    return isinstance(referenced, dict) and referenced.get("kind") == "FunctionDecl"


def source_facts(ast: dict[str, Any], file_name: str, source: bytes) -> dict[str, Any]:
    """`SourceFacts` (as a JSON-ready dict) for `file_name`, given clang's JSON AST.

    `file_name` must be spelled exactly as it was passed to clang; `source` is the
    file's content as clang read it (offsets in the AST are byte offsets into it).
    """
    collector = _Collector(file_name, source)
    collector.walk(ast)
    directives = scan_directives(source.decode("utf-8", errors="replace"))
    constructs = collector.constructs
    if directives.macro_lines:
        constructs.setdefault("macro_def", []).extend(directives.macro_lines)
    if directives.computed_include_lines:
        constructs.setdefault("computed_include", []).extend(directives.computed_include_lines)
    return {
        "constructs": {name: sorted(lines) for name, lines in sorted(constructs.items())},
        "types": {name: sorted(lines) for name, lines in sorted(collector.types.items())},
        "calls": {name: sorted(lines) for name, lines in sorted(collector.calls.items())},
        "includes": directives.includes,
        "functions": [
            {"name": function.name, "line": function.line, "calls": sorted(function.calls)}
            for function in collector.functions
        ],
    }
