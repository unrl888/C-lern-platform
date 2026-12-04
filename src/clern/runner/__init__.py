"""The runner: a separate process that takes queued submissions and judges them.

It is the only process that builds a judge with a sandbox (`clern.runner.sandbox`); the web
process only queues work and reads results. Run it with `python -m clern.runner`.
"""

from clern.runner.jobs import Claimed, Outcome, Recovery
from clern.runner.worker import Worker

__all__ = ["Claimed", "Outcome", "Recovery", "Worker"]
