"""Request bodies of the JSON API: read with a size limit, then validated.

FastAPI reads a declared body completely before anything else runs, so the API's endpoints
declare none and take the body through `json_body` instead: it stops reading as soon as
the body exceeds `Settings.api_max_body_bytes` (413), and turns validation errors into the
usual 422 without echoing the input back.
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter, ValidationError

from clern.config import Settings


def _too_large(limit: int) -> HTTPException:
    return HTTPException(status_code=413, detail={"code": "body_too_large", "limit": limit})


def json_body[T](adapter: TypeAdapter[T]) -> Callable[[Request], Coroutine[Any, Any, T]]:
    """A dependency that reads the request body as JSON for `adapter`."""

    async def read(request: Request) -> T:
        settings: Settings = request.app.state.settings
        limit = settings.api_max_body_bytes
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise _too_large(limit)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise _too_large(limit)
        try:
            return adapter.validate_json(bytes(body))
        except ValidationError as error:
            errors = error.errors(include_url=False, include_context=False, include_input=False)
            for details in errors:
                details["loc"] = ("body", *details["loc"])
            raise RequestValidationError(errors) from None

    return read
