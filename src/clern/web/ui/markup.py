"""Text that becomes markup: Markdown (statements, hints, options) and highlighted C code.

These are the only producers of `Markup` in the interface besides the templates
themselves. Markdown is rendered by markdown-it-py with raw HTML disabled, so `<script>`
in a statement comes out as text; images are disabled (they would load from anywhere) and
links get `rel="noopener noreferrer"`. Code is split into tokens by Pygments and every
token is escaped here: the output holds no text that was not escaped.
"""

import re
import secrets
from collections.abc import Callable, Sequence
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict
from markupsafe import Markup, escape
from pygments.lexers import get_lexer_by_name
from pygments.token import STANDARD_TYPES, _TokenType

from clern.tasks.models import BLANK_RE

HIGHLIGHTED_LANGUAGES = frozenset({"c", "h"})
"""Fenced code blocks in Markdown with one of these info strings are highlighted as C."""

_WHITESPACE = re.compile(r"\s+")
_C_LEXER = get_lexer_by_name("c", stripnl=False, ensurenl=True)
"""Leading blank lines are kept (`stripnl=False`), so that line numbers match the
compiler's."""


# --------------------------------------------------------------------------------------
# C code
# --------------------------------------------------------------------------------------


def _css_class(token_type: _TokenType) -> str:
    while token_type not in STANDARD_TYPES and token_type.parent is not None:
        token_type = token_type.parent
    return STANDARD_TYPES.get(token_type, "")


def _tokens(code: str) -> list[tuple[str, str]]:
    """(css class, text) pairs."""
    return [(_css_class(token_type), value) for token_type, value in _C_LEXER.get_tokens(code)]


def _span(css_class: str, text: str) -> Markup:
    if css_class in ("", "w") or not text:  # plain text and whitespace need no span
        return escape(text)
    return Markup('<span class="{}">{}</span>').format(css_class, text)


def _split_lines(
    tokens: Sequence[tuple[str, str]], piece: Callable[[str, str], Markup]
) -> list[Markup]:
    lines: list[list[Markup]] = [[]]
    for css_class, value in tokens:
        parts = value.split("\n")
        for index, part in enumerate(parts):
            if index:
                lines.append([])
            if part:
                lines[-1].append(piece(css_class, part))
    if not lines[-1]:
        lines.pop()
    return [Markup("").join(line) for line in lines]


def code_lines(code: str) -> list[Markup]:
    """`code` highlighted as C, one item per line (without the newline)."""
    if not code:
        return []
    return _split_lines(_tokens(code), _span)


def code_block(code: str) -> Markup:
    """`code` highlighted as C, lines joined by newlines (for inside `<pre><code>`)."""
    return Markup("\n").join(code_lines(code))


def fill_lines(template: str, blank: Callable[[int], Markup]) -> list[Markup]:
    """A `fill` template highlighted as C, with `blank(n)` in place of every `{{n}}`."""
    marker = f"clernblank{secrets.token_hex(4)}x"
    pattern = re.compile(rf"{marker}([0-9]+)x")
    expected = [int(number) for number in BLANK_RE.findall(template)]
    marked = BLANK_RE.sub(lambda match: f"{marker}{match[1]}x", template)
    tokens = _tokens(marked)
    found = [int(number) for _, value in tokens for number in pattern.findall(value)]
    if found != expected:
        # The lexer split a marker: give up highlighting rather than lose a blank.
        tokens = [("", marked)]

    def piece(css_class: str, text: str) -> Markup:
        parts = pattern.split(text)
        out = [_span(css_class, parts[0])]
        for index in range(1, len(parts), 2):
            out.append(blank(int(parts[index])))
            out.append(_span(css_class, parts[index + 1]))
        return Markup("").join(out)

    return _split_lines(tokens, piece)


# --------------------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------------------


def _highlight(content: str, language: str, _attrs: str) -> str:
    if language.lower() in HIGHLIGHTED_LANGUAGES:
        return str(code_block(content.rstrip("\n")))
    return ""  # markdown-it escapes it


def _link_open(
    renderer: RendererHTML, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
) -> str:
    token = tokens[index]
    href = str(token.attrGet("href") or "")
    if not href.startswith(("/", "#", "?")):
        token.attrSet("rel", "noopener noreferrer")
    return renderer.renderToken(tokens, index, options, env)


def _parser() -> MarkdownIt:
    options: dict[str, Any] = {
        "html": False,
        "linkify": False,
        "typographer": False,
        "highlight": _highlight,
    }
    md = MarkdownIt("commonmark", options).enable(["table", "strikethrough"]).disable("image")
    md.add_render_rule("link_open", _link_open)
    return md


_MD = _parser()


def markdown(text: str) -> Markup:
    """Block Markdown as HTML."""
    return Markup(_MD.render(text))


def markdown_inline(text: str) -> Markup:
    """Markdown for a short item (an option, a list entry): inline when it is one line,
    as blocks otherwise."""
    if "\n" in text.strip():
        return markdown(text)
    return Markup(_MD.renderInline(text.strip()))


def markdown_text(text: str) -> str:
    """The plain text of Markdown, whitespace collapsed (for `<option>` and the like)."""
    parts: list[str] = []
    for token in _MD.parse(text):
        if token.type == "inline" and token.children:
            for child in token.children:
                if child.type in ("text", "code_inline"):
                    parts.append(child.content)
                elif child.type in ("softbreak", "hardbreak"):
                    parts.append(" ")
        elif token.type in ("fence", "code_block"):
            parts.append(token.content)
        parts.append(" ")
    return _WHITESPACE.sub(" ", "".join(parts)).strip()
