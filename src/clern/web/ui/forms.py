"""Form posts from the pages: read with the API's size limit, then parsed by hand.

Starlette's `Request.form()` reads the whole body first; here the body is read the way the
JSON API reads one (`clern.web.api.body`): the declared length is checked, and reading stops
as soon as `Settings.api_max_body_bytes` is exceeded. Only
`application/x-www-form-urlencoded` is accepted: it is what browsers and htmx send for
these forms.
"""

from dataclasses import dataclass, field
from typing import Final
from urllib.parse import parse_qsl

from starlette.requests import Request

from clern.config import Settings

FORM_TYPE: Final = "application/x-www-form-urlencoded"
MAX_FIELDS: Final = 20_000
"""A `parsons` order sends one field per line; nothing needs more."""


class FormError(Exception):
    """The form cannot be used. `code` is a key of `wording.FORM_ERRORS`."""

    def __init__(self, code: str, status: int, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.params = params


@dataclass(frozen=True)
class Form:
    fields: dict[str, list[str]] = field(default_factory=dict)

    def get(self, name: str) -> str | None:
        """The first value of `name`, with line breaks as `\\n`."""
        values = self.fields.get(name)
        return values[0] if values else None

    def getlist(self, name: str) -> list[str]:
        return list(self.fields.get(name, ()))


def normalize(text: str) -> str:
    """Browsers send line breaks in form fields as CRLF; C programs expect LF."""
    return text.replace("\r\n", "\n")


async def read_form(request: Request) -> Form:
    settings: Settings = request.app.state.settings
    limit = settings.api_max_body_bytes
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != FORM_TYPE:
        raise FormError("unsupported_media_type", 415)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise FormError("too_large", 413, limit=limit)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise FormError("too_large", 413, limit=limit)
    try:
        pairs = parse_qsl(
            bytes(body).decode("utf-8"),
            keep_blank_values=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=MAX_FIELDS,
        )
    except (UnicodeDecodeError, ValueError):
        raise FormError("malformed", 400) from None
    fields: dict[str, list[str]] = {}
    for name, value in pairs:
        fields.setdefault(name, []).append(normalize(value))
    return Form(fields)
