"""The desktop application's own PostgreSQL: a private cluster in the user's Library.

No Docker and no system service: the cluster lives in `Paths.postgres_data`, belongs to the
user and is run with Homebrew's PostgreSQL through `pg_ctl`. The server listens on 127.0.0.1
only, has no Unix socket, and every connection authenticates with the password kept in
`Paths.postgres_password`.

More than one process may hold a `Postgres` for the same paths. Creating, starting and
stopping the server are serialised by a lock file; a process that finds the server already
running uses it, on the port written in `postmaster.pid`, so all of them agree on `url`.
The server outlives the process that started it until someone calls `stop`.

The password never appears on a command line, in a log line or in an exception message.
"""

import asyncio
import contextlib
import fcntl
import os
import re
import secrets
import shutil
import socket
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import quote

import asyncpg

from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings
from clern.log import get_logger

log = get_logger(__name__)

ROLE: Final = "clern"
"""The superuser of the cluster, and the only role in it."""
DATABASE: Final = "clern"
HOST: Final = "127.0.0.1"

MIN_MAJOR: Final = 16
"""Oldest PostgreSQL a new cluster is created with."""
INSTALL_HINT: Final = "brew install postgresql@16"
HOMEBREW_PREFIXES: tuple[Path, ...] = (Path("/opt/homebrew/opt"), Path("/usr/local/opt"))
"""Where Homebrew links its formulae: Apple silicon, then Intel Macs."""
PROGRAMS: Final = ("initdb", "pg_ctl", "pg_dump", "pg_restore", "postgres")
"""What a directory needs to be usable. `pg_ctl` runs the `postgres` next to it."""

CONFIG_FILE: Final = "clern.conf"
"""Our settings, in the data directory, included from `postgresql.conf`. Relative to it, so
no path (and no space in one) is ever written into the configuration."""
INCLUDE_LINE: Final = f"include = '{CONFIG_FILE}'"
LOCK_FILE: Final = "postgres.lock"

LOCK_TIMEOUT_S: Final = 300.0
"""Longest wait for another process that is creating, starting or stopping the server."""
VERSION_TIMEOUT_S: Final = 10.0
INITDB_TIMEOUT_S: Final = 180.0
PG_CTL_WAIT_S: Final = 60
"""What `pg_ctl` itself waits for the server to start or stop (`-t`)."""
PG_CTL_TIMEOUT_S: Final = PG_CTL_WAIT_S + 30.0
READY_TIMEOUT_S: Final = 60.0
"""Longest wait for a running server to accept connections."""
CONNECT_TIMEOUT_S: Final = 3.0
DUMP_TIMEOUT_S: Final = 600.0
RESTORE_SCRATCH: Final = f"{DATABASE}_restore"
"""A dump is restored into this database first, and takes the real one's place if whole."""
RESTORE_PREVIOUS: Final = f"{DATABASE}_previous"
STDERR_TAIL_LINES: Final = 15
STDERR_TAIL_CHARS: Final = 2000

_VERSION = re.compile(r"\(PostgreSQL\)\s+(\d+)(?:\.(\d+))?")


class PostgresError(Exception):
    """The database could not be prepared, started, stopped or dumped."""


@dataclass(frozen=True)
class Binaries:
    """A directory with PostgreSQL's programs, and their major version."""

    directory: Path
    major: str
    """Spelled as a cluster's `PG_VERSION` spells it: `16`."""

    def program(self, name: str) -> str:
        return str(self.directory / name)


def _major_key(major: str) -> tuple[int, ...]:
    return tuple(int(part) for part in major.split("."))


def _major_of(version_output: str) -> str | None:
    """`postgres (PostgreSQL) 16.13 (Homebrew)` -> `16`; before version 10, `9.6`."""
    match = _VERSION.search(version_output)
    if match is None:
        return None
    first, second = int(match.group(1)), match.group(2)
    return str(first) if first >= 10 or second is None else f"{first}.{second}"


def _formula_key(formula: Path) -> tuple[int, ...]:
    # `postgresql@16` -> (16,); anything unexpected sorts last.
    suffix = formula.name.partition("@")[2]
    try:
        return _major_key(suffix)
    except ValueError:
        return ()


def candidate_directories(postgres_bin: Path | None) -> list[Path]:
    """Directories that may hold PostgreSQL's programs, the preferred ones first."""
    if postgres_bin is not None:
        return [postgres_bin]
    found: list[Path] = []
    for prefix in HOMEBREW_PREFIXES:
        versioned = sorted(prefix.glob("postgresql@*"), key=_formula_key, reverse=True)
        found += [formula / "bin" for formula in versioned]
        found.append(prefix / "postgresql" / "bin")
    # Last, whatever a terminal would run. An application started from the Finder has a
    # minimal PATH, which is why Homebrew's directories are searched on their own.
    on_path = shutil.which("pg_ctl")
    if on_path is not None:
        found.append(Path(on_path).parent)
    return list(dict.fromkeys(found))


def _has_programs(directory: Path) -> bool:
    return all(
        (directory / name).is_file() and os.access(directory / name, os.X_OK) for name in PROGRAMS
    )


async def find_binaries(postgres_bin: Path | None, cluster_major: str | None = None) -> Binaries:
    """PostgreSQL's programs for an existing cluster of `cluster_major`, or for a new one.

    An existing cluster can only be run by its own major version. A new one gets the newest
    installed version, at least `MIN_MAJOR`.
    """
    looked = candidate_directories(postgres_bin)
    available: list[Binaries] = []
    for directory in looked:
        if not _has_programs(directory):
            continue
        try:
            output = await _run(
                "postgres --version",
                [str(directory / "postgres"), "--version"],
                time_limit_s=VERSION_TIMEOUT_S,
            )
        except PostgresError:
            continue
        major = _major_of(output)
        if major is not None:
            available.append(Binaries(directory, major))

    if not available:
        where = (
            f"in {postgres_bin}"
            if postgres_bin is not None
            else f"in Homebrew ({', '.join(map(str, HOMEBREW_PREFIXES))}) or on PATH"
        )
        raise PostgresError(
            f"PostgreSQL was not found {where} (needed: {', '.join(PROGRAMS)}); "
            f"install it with `{INSTALL_HINT}`"
        )
    found = ", ".join(sorted({b.major for b in available}, key=_major_key))

    if cluster_major is not None:
        for binaries in available:
            if binaries.major == cluster_major:
                return binaries
        raise PostgresError(
            f"the database was created by PostgreSQL {cluster_major}, which is not installed "
            f"(found: {found}); install it with `brew install postgresql@{cluster_major}`. "
            "The data was left as it is"
        )

    newest = max(available, key=lambda b: _major_key(b.major))
    if _major_key(newest.major) < (MIN_MAJOR,):
        raise PostgresError(
            f"PostgreSQL {MIN_MAJOR} or newer is needed, found only {found}; "
            f"install it with `{INSTALL_HINT}`"
        )
    return newest


class Postgres:
    """The application's PostgreSQL cluster and its server."""

    def __init__(self, paths: Paths, settings: DesktopSettings) -> None:
        self._paths = paths
        self._settings = settings
        self._binaries: Binaries | None = None
        self._password: str | None = None
        self._port: int | None = None

    def __repr__(self) -> str:
        return f"Postgres(data={str(self._paths.postgres_data)!r}, port={self._port})"

    # -- what the supervisor uses ------------------------------------------------------

    async def start(self) -> None:
        """Create the cluster if there is none, start the server unless it runs, and make
        sure the database exists. Returns once the server accepts connections."""
        self._paths.ensure()
        async with self._locked():
            await self._start_locked()

    async def healthy(self) -> bool:
        """Whether the server this object started or found accepts connections."""
        if self._port is None or self._password is None:
            return False
        return await self._probe(self._port)

    async def stop(self) -> None:
        """Shut the server down (fast: open sessions are ended) if it runs, whoever
        started it. Nothing happens when it does not run."""
        data = self._paths.postgres_data
        if not (data / "PG_VERSION").is_file():
            # Nothing was ever created here; in particular no directory is made now.
            self._port = None
            return
        async with self._locked():
            if _running(data) is None:
                self._port = None
                return
            binaries = self._binaries or await find_binaries(
                self._settings.postgres_bin, _cluster_major(data)
            )
            try:
                await _run(
                    "pg_ctl stop",
                    [
                        binaries.program("pg_ctl"),
                        "stop",
                        "-D",
                        str(data),
                        "-m",
                        "fast",
                        "-w",
                        "-t",
                        str(PG_CTL_WAIT_S),
                        "-s",
                    ],
                    time_limit_s=PG_CTL_TIMEOUT_S,
                )
            except PostgresError:
                if _running(data) is not None:
                    raise
            self._port = None
            log.info("postgres stopped", data=str(data))

    async def dump(self, target: Path) -> None:
        """Dump the database in pg_dump's custom format to `target`, which appears whole or
        not at all."""
        binaries, password, port = self._started()
        partial = target.with_name(f".{target.name}.partial")
        try:
            await _run(
                "pg_dump",
                [
                    binaries.program("pg_dump"),
                    "--format=custom",
                    f"--file={partial}",
                    f"--host={HOST}",
                    f"--port={port}",
                    f"--username={ROLE}",
                    "--no-password",
                    f"--dbname={DATABASE}",
                ],
                time_limit_s=DUMP_TIMEOUT_S,
                env=_child_env(password),
                secret=password,
            )
            # pg_dump has synced the file; the rename and the directory entry are ours.
            partial.chmod(0o600)
            partial.replace(target)
            _sync_directory(target.parent)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise

    async def restore(self, source: Path) -> None:
        """Replace the database with the contents of a dump made by `dump`.

        The dump is loaded into a database of its own and swapped in only when it loaded
        whole: a broken dump leaves the data as it was. Whoever is connected is cut off,
        so the web server and the runner must not be running.
        """
        binaries, password, port = self._started()
        try:
            admin = await self._connect(port, "postgres")
        except Exception as exc:
            message = _scrub(f"{type(exc).__name__}: {exc}", password)
            raise PostgresError(f"cannot connect to restore the database: {message}") from None
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{RESTORE_SCRATCH}" WITH (FORCE)')
            await admin.execute(f'DROP DATABASE IF EXISTS "{RESTORE_PREVIOUS}" WITH (FORCE)')
            await admin.execute(f'CREATE DATABASE "{RESTORE_SCRATCH}"')
            try:
                await _run(
                    "pg_restore",
                    [
                        binaries.program("pg_restore"),
                        "--no-owner",
                        "--exit-on-error",
                        f"--host={HOST}",
                        f"--port={port}",
                        f"--username={ROLE}",
                        "--no-password",
                        f"--dbname={RESTORE_SCRATCH}",
                        str(source),
                    ],
                    time_limit_s=DUMP_TIMEOUT_S,
                    env=_child_env(password),
                    secret=password,
                )
            except BaseException:
                await admin.execute(f'DROP DATABASE IF EXISTS "{RESTORE_SCRATCH}" WITH (FORCE)')
                raise
            # A database cannot be renamed while somebody is connected to it.
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1",
                DATABASE,
            )
            await admin.execute(f'ALTER DATABASE "{DATABASE}" RENAME TO "{RESTORE_PREVIOUS}"')
            await admin.execute(f'ALTER DATABASE "{RESTORE_SCRATCH}" RENAME TO "{DATABASE}"')
            await admin.execute(f'DROP DATABASE "{RESTORE_PREVIOUS}" WITH (FORCE)')
        except PostgresError:
            raise
        except Exception as exc:
            message = _scrub(f"{type(exc).__name__}: {exc}", password)
            raise PostgresError(f"cannot restore the database: {message}") from None
        finally:
            await admin.close(timeout=CONNECT_TIMEOUT_S)
        log.info("postgres database restored", source=str(source))

    @property
    def port(self) -> int:
        """The port of the running server."""
        return self._started()[2]

    @property
    def url(self) -> str:
        """SQLAlchemy URL of the database, with the password: keep it out of logs."""
        _, password, port = self._started()
        return f"postgresql+asyncpg://{ROLE}:{quote(password, safe='')}@{HOST}:{port}/{DATABASE}"

    # -- starting ---------------------------------------------------------------------

    async def _start_locked(self) -> None:
        data = self._paths.postgres_data
        if data.exists():
            major = _cluster_major(data)
            password = self._read_password()
            binaries = self._binaries or await find_binaries(self._settings.postgres_bin, major)
        else:
            binaries = await find_binaries(self._settings.postgres_bin)
            await self._create_cluster(binaries)
            password = self._read_password()
        self._binaries, self._password = binaries, password

        port = await self._running_port()
        if port is None:
            port = await self._launch(binaries)
        else:
            log.info("postgres already running", data=str(data), port=port)
        self._port = port
        await self._ensure_database(port)

    def _read_password(self) -> str:
        path = self._paths.postgres_password
        try:
            password = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            raise PostgresError(
                f"the database in {self._paths.postgres_data} exists but its password file "
                f"{path} is missing, so the application cannot log in. Restore the file from "
                "where it was copied with the data, or move the database directory away to "
                "start with an empty one"
            ) from None
        except OSError as exc:
            raise PostgresError(f"cannot read the password file {path}: {exc}") from exc
        if not password:
            raise PostgresError(f"the password file {path} is empty")
        return password

    async def _create_cluster(self, binaries: Binaries) -> None:
        """Run initdb in a staging directory and move the finished cluster into place, so
        that `postgres_data` either holds a whole cluster or does not exist."""
        data = self._paths.postgres_data
        staging = data.with_name(f"{data.name}.new")
        if staging.exists():
            shutil.rmtree(staging)  # left by a first start that did not finish
        password_file = self._paths.postgres_password
        _write_private(password_file, secrets.token_urlsafe(32))

        common = [binaries.program("initdb"), "-D", str(staging), "-U", ROLE]
        common += [f"--pwfile={password_file}", "--auth=scram-sha-256", "--encoding=UTF8"]
        # The C locale exists everywhere; ICU's root locale then gives every database a
        # collation and case rules that know Cyrillic, without naming an OS locale.
        common += ["--locale=C", "--data-checksums", "--no-instructions"]
        icu = ["--locale-provider=icu", "--icu-locale=und"]
        try:
            await _run("initdb", common + icu, time_limit_s=INITDB_TIMEOUT_S)
        except PostgresError as exc:
            if "ICU is not supported" not in str(exc):
                raise
            shutil.rmtree(staging, ignore_errors=True)
            await _run("initdb", common, time_limit_s=INITDB_TIMEOUT_S)
            icu = []
        _ensure_include(staging)
        staging.rename(data)
        log.info("postgres cluster created", data=str(data), version=binaries.major, icu=bool(icu))

    async def _running_port(self) -> int | None:
        """The port of a server already running on the cluster, once it accepts connections;
        None when none runs."""
        data = self._paths.postgres_data
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_TIMEOUT_S
        while True:
            running = _running(data)
            if running is None:
                return None
            pid, port = running
            if port is not None and await self._probe(port):
                return port
            if loop.time() > deadline:
                raise PostgresError(
                    f"PostgreSQL (process {pid}) runs on {data} but does not accept "
                    f"connections; see {self._paths.log('postgres')}. If no such server "
                    "runs, remove postmaster.pid from the database directory"
                )
            await asyncio.sleep(0.2)

    async def _launch(self, binaries: Binaries) -> int:
        data = self._paths.postgres_data
        preferred = self._settings.postgres_port
        port = preferred if _port_is_free(preferred) else _free_port()
        _write_private(data / CONFIG_FILE, _server_config(port))
        _ensure_include(data)

        server_log = self._paths.log("postgres")
        offset = server_log.stat().st_size if server_log.exists() else 0
        try:
            await _run(
                "pg_ctl start",
                [
                    binaries.program("pg_ctl"),
                    "start",
                    "-D",
                    str(data),
                    "-l",
                    str(server_log),
                    "-w",
                    "-t",
                    str(PG_CTL_WAIT_S),
                    "-s",
                ],
                time_limit_s=PG_CTL_TIMEOUT_S,
            )
        except PostgresError as exc:
            detail = _tail(_read_from(server_log, offset), secret=self._password)
            raise PostgresError(f"{exc}; server log: {detail or '(empty)'}") from None
        if not await self._wait_until_accepting(port):
            raise PostgresError(
                f"PostgreSQL started on port {port} but does not accept connections; "
                f"see {server_log}"
            )
        log.info("postgres started", data=str(data), port=port, preferred_port=preferred)
        return port

    async def _wait_until_accepting(self, port: int) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_TIMEOUT_S
        while not await self._probe(port):
            if loop.time() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    async def _ensure_database(self, port: int) -> None:
        try:
            connection = await self._connect(port, "postgres")
            try:
                exists = await connection.fetchval(
                    "SELECT 1 FROM pg_database WHERE datname = $1", DATABASE
                )
                if exists is None:
                    await connection.execute(f'CREATE DATABASE "{DATABASE}"')
                    log.info("postgres database created", database=DATABASE)
            finally:
                await connection.close(timeout=CONNECT_TIMEOUT_S)
        except Exception as exc:
            message = _scrub(f"{type(exc).__name__}: {exc}", self._password)
            raise PostgresError(f"cannot prepare the database {DATABASE!r}: {message}") from None

    # -- connections, state -----------------------------------------------------------

    async def _connect(self, port: int, database: str) -> asyncpg.Connection:
        return await asyncpg.connect(
            host=HOST,
            port=port,
            user=ROLE,
            password=self._password,
            database=database,
            timeout=CONNECT_TIMEOUT_S,
            ssl=False,
        )

    async def _probe(self, port: int) -> bool:
        """Whether the server on `port` lets us in and answers a query."""
        try:
            connection = await self._connect(port, "postgres")
        except Exception:
            return False
        try:
            return bool(await connection.fetchval("SELECT 1", timeout=CONNECT_TIMEOUT_S) == 1)
        except Exception:
            return False
        finally:
            connection.terminate()

    def _started(self) -> tuple[Binaries, str, int]:
        if self._binaries is None or self._password is None or self._port is None:
            raise PostgresError("the database server is not started")
        return self._binaries, self._password, self._port

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        """Hold the lock that serialises creating, starting and stopping the server across
        processes. Polled rather than blocking, so the event loop keeps running."""
        path = self._paths.home / LOCK_FILE
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if loop.time() > deadline:
                        raise PostgresError(
                            f"another process has held {path} for {LOCK_TIMEOUT_S:.0f} s"
                        ) from None
                    await asyncio.sleep(0.1)
            yield
        finally:
            os.close(fd)  # releases the lock


# -- the cluster on disk -------------------------------------------------------------------


def _cluster_major(data: Path) -> str:
    try:
        return (data / "PG_VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        raise PostgresError(
            f"{data} exists but is not a PostgreSQL database cluster (no PG_VERSION); "
            "move it away to start with an empty database"
        ) from None


def _server_config(port: int) -> str:
    lines = [
        "# Written by C-lern before every start of the server: changes here are lost.",
        "listen_addresses = '127.0.0.1'",
        f"port = {port}",
        "unix_socket_directories = ''",
        # One learner, a web server and a runner: a small footprint is plenty.
        "max_connections = 40",
        "shared_buffers = 64MB",
        "min_wal_size = 32MB",
        "max_wal_size = 256MB",
        "password_encryption = 'scram-sha-256'",
    ]
    return "\n".join(lines) + "\n"


def _ensure_include(data: Path) -> None:
    """Make `postgresql.conf` read our settings last, so that they win."""
    config = data / "postgresql.conf"
    text = config.read_text(encoding="utf-8")
    if INCLUDE_LINE in text.splitlines():
        return
    with config.open("a", encoding="utf-8") as file:
        file.write("\n# The settings of C-lern, the application that owns this cluster.\n")
        file.write(f"{INCLUDE_LINE}\n")


def _running(data: Path) -> tuple[int, int | None] | None:
    """The pid and port of the server running on the cluster, from `postmaster.pid`.

    The port is None while the server is still writing the file. A file left behind by a
    server that is gone means nothing runs, as for pg_ctl.
    """
    try:
        lines = (data / "postmaster.pid").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PostgresError(f"cannot read postmaster.pid in {data}: {exc}") from exc
    try:
        pid = int(lines[0])
    except (IndexError, ValueError):
        return None
    if pid <= 0 or not _alive(pid):
        return None
    try:
        port: int | None = int(lines[3])
    except (IndexError, ValueError):
        port = None
    return pid, port


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, belongs to someone else
    return True


def _port_is_free(port: int) -> bool:
    # SO_REUSEADDR as the server sets it: a port that only has connections in TIME_WAIT
    # (our own server's, from its last run) counts as free.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((HOST, port))
        except OSError:
            return False
    return True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        port: int = probe.getsockname()[1]
    return port


def _write_private(path: Path, text: str) -> None:
    """Replace `path` at once with a file only the user can read."""
    partial = path.with_name(f".{path.name}.partial")
    partial.unlink(missing_ok=True)
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    partial.replace(path)
    _sync_directory(path.parent)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_from(path: Path, offset: int) -> str:
    try:
        with path.open("rb") as file:
            file.seek(offset)
            return file.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


# -- child processes -----------------------------------------------------------------------


def _child_env(password: str | None = None) -> dict[str, str]:
    """The environment of PostgreSQL's programs. The user's own PG* settings (PGHOST,
    PGPORT, PGDATA...) must not redirect them; messages are in English for the log."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
    env["LC_ALL"] = "C"
    if password is not None:
        env["PGPASSWORD"] = password
    return env


def _scrub(text: str, secret: str | None) -> str:
    return text.replace(secret, "[password]") if secret else text


def _tail(text: str, *, secret: str | None = None) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    tail = " | ".join(lines[-STDERR_TAIL_LINES:])[-STDERR_TAIL_CHARS:]
    return _scrub(tail, secret)


async def _run(
    label: str,
    argv: Sequence[str],
    *,
    time_limit_s: float,
    env: Mapping[str, str] | None = None,
    secret: str | None = None,
) -> str:
    """Run a program to completion and return its standard output. Failure, including a
    timeout, raises `PostgresError` naming `label` with the tail of the program's stderr."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env) if env is not None else _child_env(),
        )
    except OSError as exc:
        raise PostgresError(f"cannot run {label}: {exc}") from exc
    try:
        async with asyncio.timeout(time_limit_s):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        raise PostgresError(f"{label} did not finish within {time_limit_s:.0f} s") from None
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0:
        detail = _tail(stderr.decode("utf-8", errors="replace"), secret=secret)
        raise PostgresError(
            f"{label} failed with exit code {process.returncode}"
            + (f": {detail}" if detail else "")
        )
    return stdout.decode("utf-8", errors="replace")
