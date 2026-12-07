"""What the supervisor tells the application's window.

Whenever something changes, the supervisor prints its whole status as one JSON object on
one line of standard output, and writes the same object to `Paths.state`. The last line is
the truth: a reader needs no history. `macos/README.md` describes the same object for the
Swift side; change both together.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

type Phase = Literal["starting", "running", "stopping", "stopped", "failed"]
type SandboxState = Literal["off", "starting", "ready", "failed"]


class State(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    phase: Phase
    """`starting` until the pages can be opened, `running` from then on, `failed` when
    they cannot be served at all (the supervisor exits after printing it)."""
    url: str | None = None
    """Address of the pages, with a trailing slash; set from `running` on."""
    sandbox: SandboxState = "off"
    """Whether code can be checked. It starts after the pages and may fail on its own:
    the questions that need no code keep working."""
    message: str | None = None
    """For the learner, in Russian: what is starting, or what went wrong."""
    detail: str | None = None
    """For the error screen and the log: the technical cause, in English."""

    def line(self) -> str:
        """The status as one line of JSON, without the newline."""
        return self.model_dump_json()
