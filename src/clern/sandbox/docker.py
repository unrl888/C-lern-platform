"""`DockerSandbox`: one hardened, throw-away container per job.

The host serialises the `Job` to JSON on the container's stdin and reads exactly one
`Report` from its stdout. Job data never appears on a command line. The container is
started with `docker run --rm` and is killed by name if it outlives the job's overall
deadline; afterwards we make sure it is gone.
"""

import asyncio
import contextlib
import uuid
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from clern.sandbox.base import JobTooLarge, SandboxError, SandboxTimeout
from clern.sandbox.models import PROTOCOL_VERSION, Job, Report

SANDBOX_UID: Final = 10001
SANDBOX_GID: Final = 10001
"""The unprivileged identity baked into the image (see sandbox-image/Dockerfile)."""

CONTAINER_PREFIX: Final = "clern-job-"
CONTAINER_LABEL: Final = "clern.sandbox"

# Allowances that the supervisor applies internally and that the job does not carry.
# They mirror sandbox-image/clern_supervisor/main.py; a test keeps them in sync.
ANALYSIS_TIMEOUT_MS: Final = 20_000
VALGRIND_TIMEOUT_BASE_MS: Final = 5_000
VALGRIND_TIMEOUT_FACTOR: Final = 20

STEP_OVERHEAD_S: Final = 2.0
"""Per analysis/build/test run: wiping the work dir, writing the binary, reaping."""
STDERR_CAP: Final = 64 * 1024
CLEANUP_TIMEOUT_S: Final = 30.0

DEFAULT_SYSCTLS: Final[dict[str, str]] = {
    # SysV and POSIX IPC objects outlive the process that creates them; with none
    # allowed, one test cannot leave memory or messages behind for the next.
    "kernel.shmmni": "0",
    "kernel.msgmni": "0",
    "kernel.sem": "0 0 0 0",
    "fs.mqueue.queues_max": "0",
}


class SandboxSettings(BaseModel):
    """How `DockerSandbox` starts containers. All sizes are per container."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    docker: str = "docker"
    """Container CLI: `docker`, or a compatible one such as `podman`."""
    image: str = "clern-sandbox:dev"
    runtime: str | None = None
    """OCI runtime for `--runtime` (e.g. `runsc` for gVisor); None uses the default."""
    memory_mb: int = Field(default=512, ge=64)
    """Hard limit for everything in the container: supervisor, compiler, program and
    the contents of both tmpfs mounts. No swap."""
    cpus: float = Field(default=1.0, gt=0)
    pids_limit: int = Field(default=64, ge=16)
    work_tmpfs_mb: int = Field(default=64, ge=8)
    """Size of /work: sources, the binary and whatever the program writes."""
    work_tmpfs_inodes: int = Field(default=4096, ge=64)
    tmp_tmpfs_mb: int = Field(default=32, ge=4)
    """Size of /tmp (noexec): compiler temporaries."""
    sysctls: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_SYSCTLS))
    """Namespaced sysctls; clear them for runtimes that reject IPC sysctls."""
    max_job_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
    """Largest serialised job accepted; larger jobs are rejected before starting."""
    max_report_bytes: int = Field(default=64 * 1024 * 1024, gt=0)
    """Largest report read back; a container writing more is an error."""
    concurrency: int = Field(default=1, ge=1)
    """Jobs running at the same time; further calls wait for a free slot."""
    startup_overhead_s: float = Field(default=15.0, ge=0)
    """Allowance in the overall deadline for creating, starting and removing the
    container (on top of the job's own time limits)."""


def job_deadline_s(job: Job, startup_overhead_s: float) -> float:
    """Upper bound for the whole container run of `job`, in seconds."""
    total = startup_overhead_s
    if job.analysis is not None:
        total += ANALYSIS_TIMEOUT_MS / 1000 + STEP_OVERHEAD_S
    if job.build is not None:
        total += job.build.timeout_ms / 1000 + STEP_OVERHEAD_S
        wall_ms = job.limits.wall_time_ms
        per_test = wall_ms / 1000 + STEP_OVERHEAD_S
        if job.count_instructions:
            valgrind_ms = VALGRIND_TIMEOUT_BASE_MS + VALGRIND_TIMEOUT_FACTOR * wall_ms
            per_test += valgrind_ms / 1000 + STEP_OVERHEAD_S
        total += per_test * len(job.tests)
    return total


async def _read_capped(stream: asyncio.StreamReader, cap: int, *, strict: bool) -> bytes:
    """Read to EOF. Beyond `cap` bytes: fail if `strict`, else discard the rest."""
    chunks: list[bytes] = []
    kept = 0
    while chunk := await stream.read(65_536):
        if kept + len(chunk) > cap:
            if strict:
                raise SandboxError(f"the container wrote more than {cap} bytes of report")
            chunk = chunk[: cap - kept]
        chunks.append(chunk)
        kept += len(chunk)
    return b"".join(chunks)


async def _feed(stdin: asyncio.StreamWriter, payload: bytes) -> None:
    try:
        stdin.write(payload)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the container died early; its exit status will say why
    finally:
        stdin.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await stdin.wait_closed()


class DockerSandbox:
    """Runs each job in a fresh `docker run --rm` container with hardening flags."""

    def __init__(self, settings: SandboxSettings | None = None) -> None:
        self.settings = settings or SandboxSettings()
        self._slots = asyncio.Semaphore(self.settings.concurrency)
        self._cleanups: set[asyncio.Task[None]] = set()

    # -- configuration ----------------------------------------------------------------

    def deadline_for(self, job: Job) -> float:
        """Seconds after which the container is killed and `SandboxTimeout` raised."""
        return job_deadline_s(job, self.settings.startup_overhead_s)

    def docker_run_args(self, name: str) -> list[str]:
        """The complete `docker run` command line for a container called `name`."""
        s = self.settings
        owner = f"uid={SANDBOX_UID},gid={SANDBOX_GID},mode=0700"
        args = [
            s.docker,
            "run",
            "--rm",
            "--interactive",
            "--name",
            name,
            "--label",
            f"{CONTAINER_LABEL}=job",
            "--pull",
            "never",
            "--log-driver",
            "none",
            "--network",
            "none",
            "--ipc",
            "none",
            "--cgroupns",
            "private",
            "--hostname",
            "sandbox",
            "--read-only",
            "--tmpfs",
            f"/work:rw,exec,nosuid,nodev,size={s.work_tmpfs_mb}m,"
            f"nr_inodes={s.work_tmpfs_inodes},{owner}",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,size={s.tmp_tmpfs_mb}m,{owner}",
            "--user",
            f"{SANDBOX_UID}:{SANDBOX_GID}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(s.pids_limit),
            "--memory",
            f"{s.memory_mb}m",
            "--memory-swap",
            f"{s.memory_mb}m",
            "--cpus",
            f"{s.cpus:g}",
            "--ulimit",
            "nofile=256:256",
            "--ulimit",
            "core=0:0",
        ]
        for key, value in s.sysctls.items():
            args += ["--sysctl", f"{key}={value}"]
        if s.runtime is not None:
            args += ["--runtime", s.runtime]
        args.append(s.image)
        return args

    # -- running ----------------------------------------------------------------------

    async def run(self, job: Job) -> Report:
        payload = job.model_dump_json().encode()
        if len(payload) > self.settings.max_job_bytes:
            raise JobTooLarge(
                f"the job is {len(payload)} bytes, more than the allowed "
                f"{self.settings.max_job_bytes}"
            )
        async with self._slots:
            raw = await self._run_container(payload, self.deadline_for(job))
        try:
            report = Report.model_validate_json(raw)
        except ValidationError as exc:
            raise SandboxError(f"the container's answer is not a valid report: {exc}") from exc
        if report.version != PROTOCOL_VERSION:
            raise SandboxError(
                f"the sandbox image speaks protocol version {report.version}, this code "
                f"version {PROTOCOL_VERSION}: rebuild the sandbox image (make sandbox-image)"
            )
        return report

    async def _run_container(self, payload: bytes, deadline_s: float) -> bytes:
        name = f"{CONTAINER_PREFIX}{uuid.uuid4().hex}"
        try:
            process = await asyncio.create_subprocess_exec(
                *self.docker_run_args(name),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise SandboxError(f"cannot run {self.settings.docker!r}: {exc}") from exc

        clean_exit = False
        try:
            try:
                async with asyncio.timeout(deadline_s):
                    stdout, stderr = await self._exchange(process, payload)
                    returncode = await process.wait()
            except TimeoutError:
                raise SandboxTimeout(
                    f"the job did not finish within its deadline of {deadline_s:.1f} s"
                ) from None
            # `docker run --rm` returns only after the container has been removed.
            clean_exit = returncode == 0
        finally:
            if not clean_exit:
                await self._ensure_removed(process, name)

        if returncode == 0 and stdout:
            return stdout
        detail = stderr.decode("utf-8", errors="replace").strip()
        if returncode == 0:
            raise SandboxError("the container exited without a report")
        if returncode == 125:
            raise SandboxError(f"{self.settings.docker} could not run the container: {detail}")
        if returncode == 137:
            raise SandboxError(
                "the container was killed (out of memory or from outside)"
                + (f": {detail}" if detail else "")
            )
        raise SandboxError(
            f"the container exited with code {returncode} without a report"
            + (f": {detail}" if detail else "")
        )

    async def _exchange(
        self, process: asyncio.subprocess.Process, payload: bytes
    ) -> tuple[bytes, bytes]:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        feeder = asyncio.create_task(_feed(process.stdin, payload))
        out_reader = asyncio.create_task(
            _read_capped(process.stdout, self.settings.max_report_bytes, strict=True)
        )
        err_reader = asyncio.create_task(_read_capped(process.stderr, STDERR_CAP, strict=False))
        tasks = (feeder, out_reader, err_reader)
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return out_reader.result(), err_reader.result()

    # -- cleanup ----------------------------------------------------------------------

    async def _ensure_removed(self, process: asyncio.subprocess.Process, name: str) -> None:
        """Kill and remove the container, even if our caller is being cancelled."""
        task = asyncio.create_task(self._remove(process, name))
        self._cleanups.add(task)
        task.add_done_callback(self._cleanups.discard)
        await asyncio.shield(task)

    async def _remove(self, process: asyncio.subprocess.Process, name: str) -> None:
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + CLEANUP_TIMEOUT_S
        await self._docker_quietly("kill", name)
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        # A container can still be there: being auto-removed, or created by a request
        # that was in flight when the CLI died.
        while await self._container_exists(name):
            if loop.time() > give_up_at:
                raise SandboxError(f"container {name} could not be removed")
            await self._docker_quietly("rm", "--force", name)
            await asyncio.sleep(0.2)

    async def _docker_quietly(self, *args: str) -> tuple[int, bytes]:
        try:
            process = await asyncio.create_subprocess_exec(
                self.settings.docker,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return -1, b""
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return -1, b""
        return process.returncode if process.returncode is not None else -1, stderr

    async def _container_exists(self, name: str) -> bool:
        # Non-zero means "no such container"; anything else (an unreachable daemon, a
        # missing CLI) leaves nothing we could remove either.
        returncode, _ = await self._docker_quietly("container", "inspect", name)
        return returncode == 0
