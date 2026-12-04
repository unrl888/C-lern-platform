"""Structured logging: structlog for our own code, stdlib `logging` routed through the same chain.

Every record, whether it comes from structlog or from a stdlib logger (uvicorn, SQLAlchemy,
Alembic), ends up in one handler on the root logger and is rendered by the same processors:
JSON lines in production, a coloured console format in development. Context bound with
`structlog.contextvars` (the request id) is attached to both kinds of records.
"""

import logging
import sys

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

# Our handler on the root logger. Kept so that reconfiguring replaces it instead of adding a
# second one, and so that handlers installed by others (pytest's caplog) are left alone.
_handler: logging.Handler | None = None


def _drop_color_message(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    # uvicorn passes an ANSI-coloured copy of its message as `extra`; it is noise here.
    event_dict.pop("color_message", None)
    return event_dict


def configure_logging(*, level: str = "INFO", json: bool = False) -> None:
    """Configure structlog and stdlib logging. Safe to call more than once."""
    global _handler

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.ExtraAdder(),
        _drop_color_message,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.StackInfoRenderer(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    renderer: list[Processor]
    if json:
        renderer = [structlog.processors.dict_tracebacks, structlog.processors.JSONRenderer()]
    else:
        renderer = [structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty())]

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, *renderer],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    if _handler is not None:
        root.removeHandler(_handler)
    root.addHandler(handler)
    root.setLevel(level)
    _handler = handler

    # uvicorn installs its own handlers; drop them so its records reach ours. Its access log is
    # silenced because our middleware writes one access line per request, with the request id.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger named like a stdlib logger (`clern.web.access`, ...)."""
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger
