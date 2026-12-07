"""Form posts from the pages: read with the API's size limit, then parsed by hand.

Starlette's `Request.form()` reads the whole body first; here the body is read the way the
JSON API reads one (`clern.web.api.body`): the declared length is checked, and reading stops
as soon as `Settings.api_max_body_bytes` is exceeded. Only
`application/x-www-form-urlencoded` is accepted: it is what browsers and htmx send for
these forms. The one form that sends a file (a photo for behind the pages) is
`multipart/form-data`, read by `read_upload` with a limit of its own.
"""

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import parse_qsl

from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from clern.config import Settings

FORM_TYPE: Final = "application/x-www-form-urlencoded"
UPLOAD_TYPE: Final = "multipart/form-data"
MAX_FIELDS: Final = 20_000
"""A `parsons` order sends one field per line; nothing needs more."""
UPLOAD_OVERHEAD: Final = 64 * 1024
"""Room in a multipart body besides the file: the boundaries and the part's headers."""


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


@dataclass(frozen=True)
class Upload:
    filename: str
    """The name the file had on the learner's computer; may be anything."""
    data: bytes


async def read_upload(request: Request, name: str, limit: int) -> Upload:
    """The file sent as the field `name` of a `multipart/form-data` form, at most `limit`
    bytes. The body may be a little larger than the file (`UPLOAD_OVERHEAD`), and reading
    stops as soon as it is more. A form sent without a file chosen gives an empty one."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != UPLOAD_TYPE:
        raise FormError("unsupported_media_type", 415)
    body_limit = limit + UPLOAD_OVERHEAD
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > body_limit:
        raise FormError("too_large", 413, limit=limit)

    async def body() -> AsyncGenerator[bytes]:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > body_limit:
                raise FormError("too_large", 413, limit=limit)
            yield chunk

    parser = MultiPartParser(request.headers, body(), max_files=1, max_fields=10)
    try:
        form = await parser.parse()
    except MultiPartException:
        raise FormError("malformed", 400) from None
    try:
        file = form.get(name)
        if not isinstance(file, UploadFile):
            return Upload("", b"")
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise FormError("too_large", 413, limit=limit)
        return Upload(file.filename or "", data)
    finally:
        await form.close()
