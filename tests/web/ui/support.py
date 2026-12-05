"""Helpers for the HTML interface tests: reading pages, posting forms, finishing
submissions."""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.runner import Worker

from ...services.support import ScriptedJudge

Factory = async_sessionmaker[AsyncSession]
type Start = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]

HTMX = {"HX-Request": "true"}
FORM = "application/x-www-form-urlencoded"


async def process(factory: Factory, url: str, judge: ScriptedJudge, count: int = 1) -> None:
    """Let the runner's worker take `count` submissions off the queue."""
    worker = Worker(factory, judge, url)
    async with worker.connected():
        for _ in range(count):
            assert await worker.process_next() is not None


def submission_id(response: httpx.Response) -> int:
    """The id of the submission a form post redirected to."""
    assert response.status_code == 303, (response.status_code, response.text[:2000])
    location = response.headers["location"]
    assert location.startswith("/submissions/"), location
    return int(location.rsplit("/", 1)[1])


# --------------------------------------------------------------------------------------
# Reading pages
# --------------------------------------------------------------------------------------


URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "hx-get", "hx-post", "poster"})


@dataclass(frozen=True)
class Element:
    tag: str
    attrs: dict[str, str]


class Page(HTMLParser):
    """An HTML document taken apart: elements with their attributes, the text, scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[Element] = []
        self.text_parts: list[str] = []
        self.inline_scripts: list[str] = []
        self.style_elements = 0
        self._script: list[str] | None = None
        self._script_has_src = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        self.elements.append(Element(tag, values))
        if tag == "script":
            self._script = []
            self._script_has_src = "src" in values
        elif tag == "style":
            self.style_elements += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._script is not None:
            body = "".join(self._script)
            if body.strip() or not self._script_has_src:
                self.inline_scripts.append(body)
            self._script = None

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)
        else:
            self.text_parts.append(data)

    @property
    def text(self) -> str:
        """The text, whitespace collapsed (no-break spaces too)."""
        return re.sub(r"\s+", " ", "".join(self.text_parts)).strip()

    def find(
        self, tag: str | None = None, class_: str | None = None, **attrs: str
    ) -> list[Element]:
        """Elements by tag, one of their classes and attribute values; `_` in a keyword
        stands for `-` (`data_pending=""` matches the attribute `data-pending`)."""
        wanted = {name.replace("_", "-"): value for name, value in attrs.items()}
        found = []
        for element in self.elements:
            if tag is not None and element.tag != tag:
                continue
            if class_ is not None and class_ not in element.attrs.get("class", "").split():
                continue
            if all(element.attrs.get(name) == value for name, value in wanted.items()):
                found.append(element)
        return found

    def urls(self) -> list[str]:
        return [
            value
            for element in self.elements
            for name, value in element.attrs.items()
            if name in URL_ATTRIBUTES
        ]

    def event_handlers(self) -> list[str]:
        return [
            f"{element.tag}[{name}]"
            for element in self.elements
            for name in element.attrs
            if name.startswith("on")
        ]

    def style_attributes(self) -> list[str]:
        return [element.tag for element in self.elements if "style" in element.attrs]


def parse(html: str) -> Page:
    page = Page()
    page.feed(html)
    page.close()
    return page


async def page(client: httpx.AsyncClient, url: str, status: int = 200) -> Page:
    response = await client.get(url)
    assert response.status_code == status, (url, response.status_code, response.text[:3000])
    assert response.headers["content-type"].startswith("text/html"), url
    return parse(response.text)


async def post_form(
    client: httpx.AsyncClient,
    url: str,
    data: dict[str, str] | list[tuple[str, str]] | None = None,
    *,
    htmx: bool = False,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Post `data` urlencoded, as a browser posts a form."""
    sent = {"Content-Type": FORM, **(HTMX if htmx else {}), **(headers or {})}
    body: Any = httpx.QueryParams(data or {})
    return await client.post(url, content=str(body).encode(), headers=sent)
