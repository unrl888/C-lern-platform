"""What runs the sandbox containers on a Mac: a Linux virtual machine with Docker in it.

Untrusted code needs Linux containers, and macOS has none, so a virtual machine cannot be
avoided. What can be chosen is which one:

* Colima: a small machine of the application's own (`colima start clern`), started with the
  application and stopped with it. Nothing of the Mac is mounted into it and it never
  becomes the `docker` command's default, so the user's other Docker work is unaffected.
* Docker Desktop: started when it is not running, never stopped: it also serves the
  user's other projects.
* external: whatever `docker` already talks to.

The runner reaches the chosen one through `DOCKER_HOST` (`Engine.env`).
"""

import asyncio
import hashlib
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path

from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings
from clern.log import get_logger

log = get_logger(__name__)

SOURCE_LABEL = "dev.clern.sandbox.source"
"""Label of the sandbox image: a digest of the files it was built from."""

DEFAULT_IMAGE = "clern-sandbox:dev"
DOCKER_DESKTOP_APP = Path("/Applications/Docker.app")

PROBE_TIMEOUT_S = 10.0
START_TIMEOUT_S = 900.0  # the first start downloads the machine's disk image
STOP_TIMEOUT_S = 120.0
BUILD_TIMEOUT_S = 1800.0
READY_TIMEOUT_S = 180.0
LOG_TAIL_BYTES = 2000


class EngineError(Exception):
    """The sandbox engine could not be started, or its image could not be built."""


def source_digest(directory: Path) -> str:
    """A digest of every file under `directory`: it changes when the image must be rebuilt."""
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(directory).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class Engine:
    """A Docker daemon the runner can use. Subclasses say how it is started and stopped."""

    name = "external"

    def __init__(
        self, paths: Paths, settings: DesktopSettings, *, image: str = DEFAULT_IMAGE
    ) -> None:
        self.paths = paths
        self.settings = settings
        self.image = image

    # -- what subclasses change ---------------------------------------------------------

    @property
    def docker_host(self) -> str | None:
        """The daemon's address; None leaves the choice to the `docker` command."""
        return None

    async def _launch(self) -> None:
        raise EngineError(
            "docker does not answer; start Docker, or set CLERN_DESKTOP_ENGINE to colima"
        )

    async def stop(self) -> None:
        """Stop the engine if it is the application's own. Here: nothing to stop."""

    # -- the interface the supervisor uses ----------------------------------------------

    def env(self) -> dict[str, str]:
        """Environment that makes `docker` talk to this engine."""
        host = self.docker_host
        return {"DOCKER_HOST": host} if host is not None else {}

    async def healthy(self) -> bool:
        """The daemon answers."""
        try:
            code, _ = await self._docker("version", "--format", "{{.Server.Version}}")
        except EngineError:
            return False
        return code == 0

    async def start(self) -> None:
        """Make the daemon answer: start it when it does not, and wait for it."""
        if await self.healthy():
            return
        await self._launch()
        clock = asyncio.get_running_loop().time
        deadline = clock() + READY_TIMEOUT_S
        while not await self.healthy():
            if clock() > deadline:
                raise EngineError(f"{self.name} started, but docker does not answer")
            await asyncio.sleep(1.0)

    async def ensure_image(self) -> None:
        """Build the sandbox image unless the one in the engine was built from these files."""
        source = self.paths.project / "sandbox-image"
        wanted = source_digest(source)
        template = f'{{{{index .Config.Labels "{SOURCE_LABEL}"}}}}'
        code, output = await self._docker("image", "inspect", "--format", template, self.image)
        if code == 0 and output.strip() == wanted:
            return
        log.info("building the sandbox image", image=self.image, engine=self.name)
        label = f"{SOURCE_LABEL}={wanted}"
        command = [self._docker_cli(), "build", "--label", label, "--tag", self.image, str(source)]
        code = await self._logged(command, timeout_s=BUILD_TIMEOUT_S)
        if code != 0:
            raise EngineError(f"the sandbox image could not be built: {self._log_tail()}")

    # -- helpers ------------------------------------------------------------------------

    def _docker_cli(self) -> str:
        path = shutil.which("docker")
        if path is None:
            raise EngineError("the docker command is not installed")
        return path

    def _environment(self) -> Mapping[str, str]:
        return {**os.environ, **self.env()}

    async def _docker(self, *args: str) -> tuple[int, str]:
        """Run a quick `docker` command; its exit code and standard output."""
        process = await asyncio.create_subprocess_exec(
            self._docker_cli(),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=self._environment(),
        )
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_S):
                stdout, _ = await process.communicate()
        except TimeoutError:
            process.kill()
            await process.wait()
            return 1, ""
        return process.returncode or 0, stdout.decode("utf-8", errors="replace")

    async def _logged(self, command: Sequence[str], *, timeout_s: float) -> int:
        """Run a slow command with its output appended to the engine's log; its exit code."""
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        with self.paths.log("engine").open("ab") as output:
            output.write(f"$ {' '.join(command)}\n".encode())
            output.flush()
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=output,
                    stderr=output,
                    env=self._environment(),
                )
            except OSError as error:
                raise EngineError(f"cannot run {command[0]}: {error}") from error
            try:
                async with asyncio.timeout(timeout_s):
                    return await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()
                raise EngineError(
                    f"{Path(command[0]).name} did not finish in {timeout_s:g} s"
                ) from None

    def _log_tail(self) -> str:
        try:
            data = self.paths.log("engine").read_bytes()
        except OSError:
            return "no output"
        return data[-LOG_TAIL_BYTES:].decode("utf-8", errors="replace").strip() or "no output"


class Colima(Engine):
    """The application's own Colima machine."""

    name = "colima"

    def __init__(
        self, paths: Paths, settings: DesktopSettings, *, image: str = DEFAULT_IMAGE
    ) -> None:
        super().__init__(paths, settings, image=image)
        self.profile = settings.colima_profile

    @property
    def docker_host(self) -> str:
        home = os.environ.get("COLIMA_HOME") or str(Path.home() / ".colima")
        return f"unix://{home}/{self.profile}/docker.sock"

    def start_command(self) -> list[str]:
        s = self.settings
        return [
            self._colima_cli(),
            "start",
            self.profile,
            # Leave the user's `docker` command and SSH configuration as they are.
            "--activate=false",
            "--ssh-config=false",
            # The sandbox gets its jobs over the socket: no folder of the Mac is shared
            # with the machine and no port of it is published.
            "--mount",
            "none",
            "--port-forwarder",
            "none",
            "--binfmt=false",
            "--runtime",
            "docker",
            "--vm-type",
            "vz",
            "--cpus",
            str(s.colima_cpus),
            "--memory",
            str(s.colima_memory_gb),
            "--disk",
            str(s.colima_disk_gb),
        ]

    async def _launch(self) -> None:
        code = await self._logged(self.start_command(), timeout_s=START_TIMEOUT_S)
        if code == 0:
            return
        # A machine left half-started by a crash refuses to start; stopping it clears that.
        log.warning("colima did not start; stopping the machine and trying once more")
        await self._logged(self._stop_command(force=True), timeout_s=STOP_TIMEOUT_S)
        code = await self._logged(self.start_command(), timeout_s=START_TIMEOUT_S)
        if code != 0:
            raise EngineError(f"colima could not start the machine: {self._log_tail()}")

    async def stop(self) -> None:
        code = await self._logged(self._stop_command(force=False), timeout_s=STOP_TIMEOUT_S)
        if code != 0:
            log.warning("colima did not stop the machine cleanly", exit_code=code)

    def _stop_command(self, *, force: bool) -> list[str]:
        return [self._colima_cli(), "stop", self.profile, *(["--force"] if force else [])]

    def _colima_cli(self) -> str:
        path = shutil.which("colima")
        if path is None:
            raise EngineError("colima is not installed; install it with: brew install colima")
        return path


class DockerDesktop(Engine):
    """Docker Desktop: started when needed, left running."""

    name = "docker-desktop"

    @property
    def docker_host(self) -> str:
        return f"unix://{Path.home()}/.docker/run/docker.sock"

    async def _launch(self) -> None:
        code = await self._logged([self._docker_cli(), "desktop", "start"], timeout_s=300.0)
        if code != 0:
            raise EngineError(f"Docker Desktop could not be started: {self._log_tail()}")


class Missing(Engine):
    """No engine is installed; starting says what to install."""

    name = "missing"

    async def healthy(self) -> bool:
        return False

    async def _launch(self) -> None:
        raise EngineError(
            "neither Colima nor Docker Desktop is installed; install one with: brew install colima"
        )


def build_engine(
    paths: Paths, settings: DesktopSettings, *, image: str = DEFAULT_IMAGE
) -> Engine | None:
    """The engine `settings.engine` names; None when the sandbox is switched off."""
    kind = settings.engine
    if kind == "none":
        return None
    if kind == "auto":
        if shutil.which("colima") is not None:
            kind = "colima"
        elif DOCKER_DESKTOP_APP.exists():
            kind = "docker-desktop"
        else:
            return Missing(paths, settings, image=image)
    if kind == "colima":
        return Colima(paths, settings, image=image)
    if kind == "docker-desktop":
        return DockerDesktop(paths, settings, image=image)
    return Engine(paths, settings, image=image)
