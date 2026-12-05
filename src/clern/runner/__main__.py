"""`python -m clern.runner`: judge queued submissions until stopped.

The first SIGINT or SIGTERM lets the job in hand finish and then exits; a second one
abandons it (the submission is requeued at the next start).
"""

import asyncio
import signal
import sys

from clern.config import Settings, get_settings
from clern.db.session import create_engine, create_sessionmaker
from clern.log import configure_logging, get_logger
from clern.runner.sandbox import build_judge, sandbox_settings
from clern.runner.worker import Worker

log = get_logger("clern.runner")


async def run(settings: Settings) -> None:
    engine = create_engine(settings)
    worker = Worker(
        create_sessionmaker(engine),
        build_judge(settings),
        settings.database_url,
        poll_interval_s=settings.runner_poll_interval_s,
        job_timeout_s=settings.runner_job_timeout_s,
        zone=settings.zone,
    )
    loop = asyncio.get_running_loop()
    main = asyncio.current_task()
    received: list[str] = []

    def on_signal(signum: signal.Signals) -> None:
        received.append(signum.name)
        if len(received) == 1:
            log.info("stopping after the current job", signal=signum.name)
            worker.stop()
        elif main is not None:
            log.warning("stopping now, abandoning the current job", signal=signum.name)
            main.cancel()

    handled = (signal.SIGINT, signal.SIGTERM)
    for signum in handled:
        loop.add_signal_handler(signum, on_signal, signum)
    image = sandbox_settings(settings).image
    log.info("runner started", sandbox_image=image, queue_poll_s=settings.runner_poll_interval_s)
    try:
        await worker.run()
    except asyncio.CancelledError:
        if len(received) < 2:
            raise
    finally:
        for signum in handled:
            loop.remove_signal_handler(signum)
        await engine.dispose()


def main() -> int:
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)
    asyncio.run(run(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
