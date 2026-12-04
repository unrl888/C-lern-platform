"""Running untrusted C code in an isolated, resource-limited container.

`DockerSandbox` and `SandboxSettings` are loaded on first use. A process that needs only
the data models in `clern.sandbox.models`, as the web application does, never imports the
module that starts containers.
"""

from typing import TYPE_CHECKING

from clern.sandbox.base import JobTooLarge, Sandbox, SandboxError, SandboxTimeout

if TYPE_CHECKING:
    from clern.sandbox.docker import DockerSandbox, SandboxSettings

__all__ = [
    "DockerSandbox",
    "JobTooLarge",
    "Sandbox",
    "SandboxError",
    "SandboxSettings",
    "SandboxTimeout",
]

_LAZY = frozenset({"DockerSandbox", "SandboxSettings"})


def __getattr__(name: str) -> object:
    if name in _LAZY:
        from clern.sandbox import docker

        return getattr(docker, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
