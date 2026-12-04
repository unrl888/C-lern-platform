"""Why a service refused an operation. Each error carries a stable `code` and structured
`params`; wording is the UI's job, status codes the API's."""

from typing import Any


class ServiceError(Exception):
    """Base class: the operation was refused; nothing was written."""

    code: str = "error"

    def __init__(self, code: str | None = None, **params: Any) -> None:
        if code is not None:
            self.code = code
        self.params: dict[str, Any] = params
        details = ", ".join(f"{key}={value!r}" for key, value in params.items())
        super().__init__(f"{self.code}: {details}" if details else self.code)


class NotFound(ServiceError):
    """No such course, task or submission (or a task that is archived and unused)."""

    code = "not_found"

    def __init__(self, what: str, id: int) -> None:
        super().__init__(what=what, id=id)


class InvalidInput(ServiceError):
    """The input does not fit the task or cannot be stored: wrong shape, wrong task type,
    a NUL character, an unknown id. `code` says which."""

    code = "invalid_input"


class InputTooLarge(ServiceError):
    """A source, an input or an assembled program is larger than allowed."""

    code = "too_large"

    def __init__(self, what: str, size: int, limit: int) -> None:
        super().__init__(what=what, size=size, limit=limit)


class QueueFull(ServiceError):
    """Too many submissions and runs are already queued or running."""

    code = "queue_full"

    def __init__(self, limit: int) -> None:
        super().__init__(limit=limit)


class Conflict(ServiceError):
    """The task cannot take this operation in its current state (`no_current_version`,
    `task_archived`)."""

    code = "conflict"
