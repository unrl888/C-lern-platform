"""The real judge, built from settings. The only module of the platform's processes that
imports the Docker sandbox: it is imported by the runner's entry point and nowhere else, in
particular never by the web process (CLAUDE.md, invariant 1)."""

from typing import Any

from clern.config import Settings
from clern.judge.pipeline import SandboxJudge
from clern.judge.result import Judge
from clern.sandbox.docker import DockerSandbox, SandboxSettings


def sandbox_settings(settings: Settings) -> SandboxSettings:
    """`SandboxSettings` from the `sandbox_*` settings; unset ones keep the sandbox's defaults."""
    values: dict[str, Any] = {
        "docker": settings.sandbox_docker,
        "image": settings.sandbox_image,
        "runtime": settings.sandbox_runtime,
        "memory_mb": settings.sandbox_memory_mb,
        "cpus": settings.sandbox_cpus,
        "pids_limit": settings.sandbox_pids_limit,
        "work_tmpfs_mb": settings.sandbox_work_tmpfs_mb,
        "tmp_tmpfs_mb": settings.sandbox_tmp_tmpfs_mb,
        "startup_overhead_s": settings.sandbox_startup_overhead_s,
    }
    return SandboxSettings(**{name: value for name, value in values.items() if value is not None})


def build_judge(settings: Settings) -> Judge:
    """`SandboxJudge` on a `DockerSandbox`. Constructing it starts nothing."""
    return SandboxJudge(DockerSandbox(sandbox_settings(settings)))
