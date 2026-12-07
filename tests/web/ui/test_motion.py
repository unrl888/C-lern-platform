"""Motion: nothing blurs live, who prefers less motion gets none, glass never moves (only
what is inside it), and what htmx brings in again does not replay a page's opening. The
rules are in the Motion section of `app.css`."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx
import pytest

from clern.web.ui.render import STATIC_DIR, TEMPLATES_DIR

from ...services.support import AVERAGE, Seeded
from .support import HTMX, post_form, submission_id

CSS = (STATIC_DIR / "css" / "app.css").read_text()
NO_PREFERENCE = "prefers-reduced-motion: no-preference"
# The panes of tinted glass over the world.
GLASS = frozenset({"card", "tile", "empty-state", "sidebar", "float-chip", "button--float"})
# Blocks that come up as the page opens or as they arrive; glass stays still, so it is
# never inside one.
MOVING = frozenset(
    {
        "page-head",
        "hero__hello",
        "hero__plan",
        "hero__details",
        "crumbs",
        "error-page",
        "message",
        "task__top",
        "task__head",
        "task__foot",
        "segments",
        "lessons__legend",
        "result",
        "hint",
        "solution",
    }
)


# --------------------------------------------------------------------------------------
# The stylesheet
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    at_rules: tuple[str, ...]
    """The preludes of the at-rules around the rule, outermost first."""
    selector: str
    body: str


def rules(css: str) -> Iterator[Rule]:
    """The style rules of a stylesheet (keyframes left out)."""
    text = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    stack: list[str] = []
    last = 0
    for match in re.finditer(r"[{}]", text):
        chunk = text[last : match.start()]
        last = match.end()
        if match.group() == "{":
            stack.append(chunk.rsplit(";", 1)[-1].strip())
            continue
        prelude = stack.pop()
        if not prelude.startswith("@") and not any(p.startswith("@keyframes") for p in stack):
            yield Rule(tuple(stack), prelude, chunk)


def animation(rule: Rule) -> str | None:
    """The animation a rule sets, if any (`none` is none)."""
    found = re.findall(r"(?:^|;)\s*animation(?:-name)?\s*:\s*([^;]*)", rule.body)
    names = [value.strip() for value in found if value.strip() != "none"]
    return " ".join(names) or None


DEPTH = {"(": 1, "[": 1, ")": -1, "]": -1}


def split_top(text: str, separators: str) -> list[str]:
    """`text` cut at `separators` outside parentheses and brackets."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in text:
        depth += DEPTH.get(char, 0)
        if depth == 0 and char in separators:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def unwrap(selector: str) -> str | None:
    """The selector list inside a selector that is one whole `:is()` or `:where()`."""
    opening = re.match(r":(?:is|where)\(", selector)
    if opening is None or not selector.endswith(")"):
        return None
    inner = selector[opening.end() : -1]
    depth = 0
    for char in inner:
        depth += DEPTH.get(char, 0)
        if depth < 0:  # the first parenthesis closed before the end
            return None
    return inner


def subjects(selectors: str) -> Iterator[str]:
    """The compound selectors that say which element a selector list styles: the last of
    each selector, looked into when it is a whole `:is()` or `:where()`."""
    for selector in split_top(selectors, ","):
        inner = unwrap(selector)
        if inner is None:
            last = split_top(selector, " >+~")[-1]
            inner = unwrap(last)
            if inner is None:
                yield last
                continue
        yield from subjects(inner)


def own_classes(compound: str) -> set[str]:
    """The classes a compound selector requires, not those inside `:not()`, `:has()` and
    the like."""
    flat = compound
    while (shorter := re.sub(r"\([^()]*\)", "", flat)) != flat:
        flat = shorter
    return set(re.findall(r"\.([\w-]+)", flat))


def glass_classes() -> set[str]:
    """Every class that the templates give to glass, the glass classes themselves too."""
    found: set[str] = set()
    for template in TEMPLATES_DIR.rglob("*.html"):
        for value in re.findall(r'class="([^"]*)"', template.read_text()):
            names = set(re.sub(r"{[{%].*?[%}]}", " ", value).split())
            if names & GLASS:
                found |= names
    return found


def test_the_selector_helpers() -> None:
    found = subjects(".a > .b, :where(.c .d, .e:not(.f)), .g :is(.h > *, .i), :is(.j) .k")
    assert list(found) == [".b", ".d", ".e:not(.f)", "*", ".i", ".k"]
    assert own_classes(".e.k:not(.f, :has(.g))") == {"e", "k"}
    assert {"card", "today-card", "lesson-panel", "tile", "rating", "sidebar"} <= glass_classes()
    assert {"float-chip", "button--float"} <= glass_classes()


def test_nothing_blurs_live() -> None:
    """WebKit redraws a live blur of what is behind a pane (`backdrop-filter`) in strips
    that flicker; screenshots and Chrome do not show them. Glass is a tint, and the menu
    over the valley lays a picture of it blurred beforehand."""
    blur = re.compile(r"backdrop-?filter", re.IGNORECASE)  # backdropFilter in a script
    sheets = sorted((STATIC_DIR / "css").rglob("*.css"))
    assert sheets
    for sheet in sheets:
        text = re.sub(r"/\*.*?\*/", "", sheet.read_text(), flags=re.DOTALL)
        assert not blur.search(text), sheet.name
    for page in [*TEMPLATES_DIR.rglob("*.html"), *(STATIC_DIR / "js").glob("*.js")]:
        assert not blur.search(page.read_text()), page.name


def test_the_menu_beside_the_page_is_frosted_once() -> None:
    """Beside the page the menu lays the valley blurred by tools/world under its tint,
    where the valley is, by the stage's own numbers. Where that picture would not match
    what is behind the menu (the bar over the page of a narrow window, which goes up with
    the page, and the menu over a photo of one's own, `world--photo`), the menu is a tint
    alone, like a card."""
    menu = [
        rule
        for rule in rules(CSS)
        if any("sidebar" in own_classes(subject) for subject in subjects(rule.selector))
    ]
    beside = [
        rule
        for rule in menu
        if not any("max-width" in at for at in rule.at_rules)
        and "world--photo" not in rule.selector
    ]
    # The shorthand, which also takes the picture away.
    tinted = [rule for rule in menu if rule not in beside and "background" in rule.body]
    assert len(tinted) == 2
    for rule in tinted:
        assert re.search(r"(?:^|;)\s*background\s*:\s*var\(--glass\)\s*(?:;|$)", rule.body)
    glass = " ".join(rule.body for rule in beside)
    assert "day-glass.webp" in glass
    assert "dusk-glass.webp" in glass
    (stage,) = [
        rule.body for rule in rules(CSS) if rule.selector == ".world__stage" and not rule.at_rules
    ]
    for place in ("--world-left", "--world-top", "--world-width", "--world-height"):
        assert f"var({place})" in stage
        assert f"var({place})" in glass


def test_nothing_moves_behind_a_photo_of_ones_own() -> None:
    """A photo of one's own stands still: nothing animates it, and the valley's moving
    layers are not drawn over it (base.html)."""
    for rule in rules(CSS):
        if not animation(rule):
            continue
        for subject in subjects(rule.selector):
            assert "world__photo" not in own_classes(subject), rule.selector
    template = (TEMPLATES_DIR / "base.html").read_text()
    photo, valley = template.split('class="world__photo"', 1)[1].split("{% else %}", 1)
    assert "world__stage" not in photo
    assert "world__stage" in valley.split("{% endif %}", 1)[0]


def test_who_prefers_less_motion_gets_none() -> None:
    animated = [rule for rule in rules(CSS) if animation(rule)]
    assert len(animated) > 5
    for rule in animated:
        if rule.selector == ".spinner":
            continue  # it says that something is under way
        assert any(NO_PREFERENCE in at for at in rule.at_rules), rule.selector


def test_glass_itself_never_moves() -> None:
    glass = glass_classes()
    for rule in rules(CSS):
        if not animation(rule):
            continue
        for subject in subjects(rule.selector):
            assert not own_classes(subject) & glass, (rule.selector, subject)


# --------------------------------------------------------------------------------------
# The pages
# --------------------------------------------------------------------------------------


VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict[str, str]
    parent: Node | None = None
    children: list[Node] = field(default_factory=list)

    @property
    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def ancestors(self) -> Iterator[Node]:
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class Tree(HTMLParser):
    """A page as a tree of elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {})
        self.nodes: list[Node] = []
        self._open = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {name: value or "" for name, value in attrs}, self._open)
        self._open.children.append(node)
        self.nodes.append(node)
        if tag not in VOID:
            self._open = node

    def handle_endtag(self, tag: str) -> None:
        node: Node | None = self._open
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self._open = node.parent


async def tree(client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None) -> Tree:
    response = await client.get(url, headers=headers)
    assert response.status_code == 200, (url, response.status_code)
    parsed = Tree()
    parsed.feed(response.text)
    parsed.close()
    return parsed


def where(node: Node) -> str:
    return " > ".join(f"{n.tag}.{'.'.join(sorted(n.classes))}" for n in [*node.ancestors()][::-1])


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_glass_is_never_inside_glass_nor_inside_what_moves(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    submitted = await post_form(
        client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": "int main(void) { return 0; }\n"}
    )
    urls = [
        "/",
        f"/courses/{seeded.course_id}",
        "/stats",
        "/review",
        f"/submissions/{submission_id(submitted)}",
        f"/tasks/{seeded[AVERAGE]}/history",
        *(f"/tasks/{task}" for task in seeded.tasks.values()),
    ]
    for url in urls:
        page = await tree(client, url)
        assert any(node.classes & GLASS - {"sidebar"} for node in page.nodes), url
        for node in page.nodes:
            if node.classes & GLASS:
                around = [a for a in node.ancestors() if a.classes & (GLASS | MOVING)]
                assert not around, (url, where(node))
            # The code editor goes in beside the textarea, inside a box that is there from
            # the start.
            if node.tag == "textarea" and node.attrs.get("id") == "source":
                assert node.parent is not None
                assert "editor-card__code" in node.parent.classes, url


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_the_tiles_come_up_only_as_the_page_opens(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    course = f"/courses/{seeded.course_id}"
    opened = await tree(client, course)
    swapped = await tree(client, course, HTMX)  # a tile opens a lesson in place
    for page, entering in ((opened, True), (swapped, False)):
        (box,) = [node for node in page.nodes if "lessons__tiles" in node.classes]
        assert ("lessons__tiles--enter" in box.classes) is entering
        assert "id" not in box.attrs  # htmx would give it the old box's classes first
        # The part that htmx swaps keeps the same classes either way.
        (lessons,) = [node for node in page.nodes if node.attrs.get("id") == "lessons"]
        assert lessons.attrs["class"] == "lessons"
