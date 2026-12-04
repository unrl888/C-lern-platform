"""`python -m clern.web`: serve the app on `CLERN_HOST`:`CLERN_PORT` (the container entry point)."""

import uvicorn

from clern.config import get_settings
from clern.log import configure_logging


def main() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)
    uvicorn.run(
        "clern.web.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_config=None,  # keep our logging configuration
        access_log=False,  # the request middleware writes the access log
        server_header=False,
    )


if __name__ == "__main__":
    main()
