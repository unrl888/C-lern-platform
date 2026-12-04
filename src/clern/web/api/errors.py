"""Service errors as HTTP responses: `{"detail": {"code": ..., <params>}}`."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from clern.services.errors import (
    Conflict,
    InputTooLarge,
    InvalidInput,
    NotFound,
    QueueFull,
    ServiceError,
)

STATUS: dict[type[ServiceError], int] = {
    NotFound: 404,
    QueueFull: 409,
    Conflict: 409,
    InputTooLarge: 413,
    InvalidInput: 422,
}


def error_response(error: ServiceError) -> JSONResponse:
    status = next((code for kind, code in STATUS.items() if isinstance(error, kind)), 400)
    return JSONResponse(
        status_code=status, content={"detail": {"code": error.code, **error.params}}
    )


class ServiceRoute(APIRoute):
    """A route that answers a `ServiceError` with its status code instead of a 500."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                return await handler(request)
            except ServiceError as error:
                return error_response(error)

        return route
