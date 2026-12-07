"""The application's own PostgreSQL, run for real with the installed binaries.

Every cluster lives under pytest's temporary directory, in paths with spaces as in the real
`~/Library/Application Support/C-lern`, on free ports chosen here. Most tests share one
cluster; they leave its server running. Tests that need a server are skipped when no
PostgreSQL 16 or newer is installed; the refusals and the search for binaries run anyway.
"""

import asyncio
import os
import socket
import stat
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from clern.desktop import postgres as postgres_module
from clern.desktop.paths import Paths
from clern.desktop.postgres import MIN_MAJOR, Binaries, Postgres, PostgresError, find_binaries
from clern.desktop.settings import DesktopSettings

REPO_ROOT = Path(__file__).resolve().parents[2]
RESERVED_PORTS = frozenset({5432, 54329, 54330})
"""The user's PostgreSQL, the compose database and the installed application's: never ours."""

pytestmark = pytest.mark.asyncio(loop_scope="session")


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    env: dict[str, str] | None


@dataclass(frozen=True)
class Cluster:
    postgres: Postgres
    settings: DesktopSettings
    binaries: Binaries
    first_start: list[Command]
    """Every program the first `start()` ran."""

    @property
    def paths(self) -> Paths:
        return self.settings.paths


def _free_port(*avoid: int) -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port: int = probe.getsockname()[1]
        if port not in RESERVED_PORTS and port not in avoid:
            return port


def _settings(root: Path, port: int, **overrides: Any) -> DesktopSettings:
    return DesktopSettings(
        home=root / "Application Support" / "C-lern",
        logs=root / "Library Logs" / "C-lern",
        project=REPO_ROOT,
        postgres_port=port,
        **overrides,
    )


def _record_commands(monkeypatch: pytest.MonkeyPatch) -> list[Command]:
    commands: list[Command] = []
    real = asyncio.create_subprocess_exec

    async def recording(*argv: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        commands.append(Command(tuple(str(arg) for arg in argv), kwargs.get("env")))
        return await real(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    return commands


def _postmaster_pid(paths: Paths) -> int:
    return int((paths.postgres_data / "postmaster.pid").read_text().splitlines()[0])


_START_AND_PRINT_URL = """
import asyncio
from clern.desktop.postgres import Postgres
from clern.desktop.settings import DesktopSettings

async def main() -> None:
    settings = DesktopSettings()
    postgres = Postgres(settings.paths, settings)
    await postgres.start()
    print("url:", postgres.url)

asyncio.run(main())
"""


async def _url_from_another_process(settings: DesktopSettings) -> str:
    """Start the database the way a second process of the application would."""
    env = {
        **os.environ,
        "CLERN_DESKTOP_HOME": str(settings.home),
        "CLERN_DESKTOP_LOGS": str(settings.logs),
        "CLERN_DESKTOP_POSTGRES_PORT": str(settings.postgres_port),
    }
    if settings.postgres_bin is not None:
        env["CLERN_DESKTOP_POSTGRES_BIN"] = str(settings.postgres_bin)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _START_AND_PRINT_URL,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    async with asyncio.timeout(60):
        output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()
    [url] = [
        line.removeprefix("url: ")
        for line in output.decode().splitlines()
        if line.startswith("url: ")
    ]
    return url


async def _scalar(url: str, sql: str) -> Any:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return (await connection.execute(text(sql))).scalar_one()
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def binaries() -> Binaries:
    try:
        return await find_binaries(DesktopSettings().postgres_bin)
    except PostgresError as exc:
        pytest.skip(f"no PostgreSQL {MIN_MAJOR} or newer to run a cluster with: {exc}")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def cluster(
    tmp_path_factory: pytest.TempPathFactory, binaries: Binaries
) -> AsyncIterator[Cluster]:
    """One cluster for the module, created and started by the fixture, stopped at the end."""
    settings = _settings(tmp_path_factory.mktemp("desktop pg"), _free_port())
    postgres = Postgres(settings.paths, settings)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            commands = _record_commands(monkeypatch)
            await postgres.start()
        yield Cluster(postgres, settings, binaries, commands)
    finally:
        await postgres.stop()


@pytest_asyncio.fixture(loop_scope="session")
async def running(cluster: Cluster) -> AsyncIterator[Cluster]:
    """The shared cluster, for a test that stops it: started again afterwards."""
    try:
        yield cluster
    finally:
        await cluster.postgres.start()


# -- the shared cluster -------------------------------------------------------------------


async def test_the_first_start_creates_the_cluster_its_password_and_the_database(
    cluster: Cluster,
) -> None:
    paths = cluster.paths
    assert " " in str(paths.postgres_data)
    assert " " in str(paths.log("postgres"))
    assert (paths.postgres_data / "PG_VERSION").read_text().strip() == cluster.binaries.major
    assert stat.S_IMODE(paths.home.stat().st_mode) == 0o700

    assert stat.S_IMODE(paths.postgres_password.stat().st_mode) == 0o600
    assert len(paths.postgres_password.read_text().strip()) >= 32
    assert not (paths.home / "postgres.new").exists()

    # Every connection, local or not, logs in with the password.
    rules = [
        line.split()
        for line in (paths.postgres_data / "pg_hba.conf").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert rules
    assert {rule[-1] for rule in rules} == {"scram-sha-256"}
    assert "include = 'clern.conf'" in (paths.postgres_data / "postgresql.conf").read_text()

    assert [c.argv[0] for c in cluster.first_start].count(cluster.binaries.program("initdb")) == 1
    databases = await _scalar(
        cluster.postgres.url, "SELECT string_agg(datname, ',' ORDER BY datname) FROM pg_database"
    )
    assert databases == "clern,postgres,template0,template1"
    assert "ready to accept connections" in paths.log("postgres").read_text()


async def test_the_url_works_with_sqlalchemy(cluster: Cluster) -> None:
    postgres = cluster.postgres
    assert postgres.url.startswith("postgresql+asyncpg://clern:")
    assert postgres.url.endswith(f"@127.0.0.1:{postgres.port}/clern")
    assert await _scalar(postgres.url, "SELECT 1") == 1
    assert await _scalar(postgres.url, "SELECT current_user || '@' || current_database()") == (
        "clern@clern"
    )
    expected = {
        "listen_addresses": "127.0.0.1",
        "unix_socket_directories": "",
        "max_connections": "40",
        "shared_buffers": "64MB",
        "server_encoding": "UTF8",
        "port": str(postgres.port),
    }
    for name, value in expected.items():
        assert await _scalar(postgres.url, f"SHOW {name}") == value, name


async def test_russian_and_english_text_sorts_and_changes_case(cluster: Cluster) -> None:
    url = cluster.postgres.url
    provider = "SELECT datlocprovider::text FROM pg_database WHERE datname = 'clern'"
    assert await _scalar(url, provider) == "i"  # ICU
    assert await _scalar(url, "SELECT upper('ёжик и hedgehog')") == "ЁЖИК И HEDGEHOG"
    assert await _scalar(url, "SELECT 'Ёлка' ILIKE 'ёл%'") is True
    # Byte order would put ё after я and every capital before every small letter.
    words = "ARRAY['я', 'ёж', 'еда', 'Жук', 'b', 'A', 'а']"
    assert await _scalar(url, f"SELECT string_agg(w, ' ' ORDER BY w) FROM unnest({words}) w") == (
        "A b а еда ёж Жук я"
    )


async def test_a_second_start_changes_nothing(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (_postmaster_pid(cluster.paths), cluster.postgres.port, cluster.postgres.url)
    commands = _record_commands(monkeypatch)
    await cluster.postgres.start()
    assert (_postmaster_pid(cluster.paths), cluster.postgres.port, cluster.postgres.url) == before
    assert commands == []


async def test_another_process_uses_the_running_server(cluster: Cluster) -> None:
    # Another preferred port, so that agreeing on the port proves it was read, not guessed.
    settings = cluster.settings.model_copy(
        update={"postgres_port": _free_port(cluster.postgres.port)}
    )
    other = Postgres(cluster.paths, settings)
    assert not await other.healthy()
    with pytest.raises(PostgresError, match="not started"):
        _ = other.url

    pid = _postmaster_pid(cluster.paths)
    await other.start()
    assert (other.port, other.url) == (cluster.postgres.port, cluster.postgres.url)
    assert await other.healthy()
    assert await _url_from_another_process(settings) == cluster.postgres.url
    assert _postmaster_pid(cluster.paths) == pid


async def test_stop_then_start_keeps_the_data(running: Cluster, tmp_path: Path) -> None:
    postgres, paths = running.postgres, running.paths
    engine = create_async_engine(postgres.url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE desktop_probe (note text)"))
            await connection.execute(text("INSERT INTO desktop_probe VALUES ('ёжик и hedgehog')"))
    finally:
        await engine.dispose()
    other = Postgres(paths, running.settings)
    await other.start()

    await postgres.stop()
    assert not await postgres.healthy()
    assert not await other.healthy()
    assert not (paths.postgres_data / "postmaster.pid").exists()
    with pytest.raises(PostgresError, match="not started"):
        _ = postgres.port

    # `other` still knows the port of the server it found: its dump gets as far as pg_dump,
    # which cannot connect. Nothing is left behind.
    folder = tmp_path / "stopped"
    folder.mkdir()
    with pytest.raises(PostgresError, match="pg_dump failed"):
        await other.dump(folder / "clern.dump")
    assert list(folder.iterdir()) == []

    await postgres.stop()  # stopping a stopped server is fine, whoever asks
    await other.stop()

    await postgres.start()
    assert await postgres.healthy()
    assert await _scalar(postgres.url, "SELECT note FROM desktop_probe") == "ёжик и hedgehog"


async def test_a_busy_preferred_port_is_left_to_its_owner(running: Cluster) -> None:
    postgres, preferred = running.postgres, running.settings.postgres_port
    await postgres.stop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as squatter:
        # The stopped server's connections may still be in TIME_WAIT on the port.
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", preferred))
        squatter.listen()
        await postgres.start()
        assert postgres.port != preferred
        assert await postgres.healthy()
        assert await _scalar(postgres.url, "SELECT 1") == 1
        await postgres.stop()
    await postgres.start()
    assert postgres.port == preferred


async def test_a_pid_file_left_by_a_dead_server_does_not_prevent_a_start(
    running: Cluster,
) -> None:
    postgres, paths = running.postgres, running.paths
    await postgres.stop()
    gone = await asyncio.create_subprocess_exec("true")
    await gone.wait()
    port = running.settings.postgres_port
    lines = [str(gone.pid), str(paths.postgres_data), "0", str(port), "", "127.0.0.1", "", "ready"]
    (paths.postgres_data / "postmaster.pid").write_text("\n".join(lines) + "\n")

    await postgres.start()
    assert await postgres.healthy()
    assert _postmaster_pid(paths) != gone.pid


async def test_a_dump_is_a_custom_format_archive(
    cluster: Cluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "with space"
    folder.mkdir()
    target = folder / "clern.dump"
    commands = _record_commands(monkeypatch)
    await cluster.postgres.dump(target)
    monkeypatch.undo()

    assert [path.name for path in folder.iterdir()] == ["clern.dump"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    restore = await asyncio.create_subprocess_exec(
        cluster.binaries.program("pg_restore"),
        "--list",
        str(target),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await restore.communicate()
    assert restore.returncode == 0, stderr.decode()
    listing = stdout.decode()
    assert "Format: CUSTOM" in listing
    assert "dbname: clern" in listing

    # The password reaches pg_dump through its environment only.
    password = cluster.paths.postgres_password.read_text().strip()
    [command] = commands
    assert all(password not in arg for arg in command.argv)
    assert command.env is not None
    assert command.env["PGPASSWORD"] == password


async def _notes(postgres: Postgres) -> list[str]:
    engine = create_async_engine(postgres.url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(text("SELECT body FROM restore_notes ORDER BY body"))
            return [row[0] for row in rows]
    finally:
        await engine.dispose()


async def _databases(postgres: Postgres) -> set[str]:
    engine = create_async_engine(postgres.url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(text("SELECT datname FROM pg_database"))
            return {row[0] for row in rows}
    finally:
        await engine.dispose()


async def test_a_dump_restores_what_it_held_and_a_broken_one_changes_nothing(
    cluster: Cluster, tmp_path: Path
) -> None:
    postgres = cluster.postgres
    engine = create_async_engine(postgres.url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("DROP TABLE IF EXISTS restore_notes"))
        await connection.execute(text("CREATE TABLE restore_notes (body text)"))
        await connection.execute(text("INSERT INTO restore_notes VALUES ('до копии')"))
    dump = tmp_path / "with space" / "clern.dump"
    dump.parent.mkdir()
    await postgres.dump(dump)
    async with engine.begin() as connection:
        await connection.execute(text("INSERT INTO restore_notes VALUES ('после копии')"))
    await engine.dispose()
    assert await _notes(postgres) == ["до копии", "после копии"]

    broken = tmp_path / "broken.dump"
    broken.write_bytes(dump.read_bytes()[: dump.stat().st_size // 2])
    with pytest.raises(PostgresError, match="pg_restore"):
        await postgres.restore(broken)
    assert await _notes(postgres) == ["до копии", "после копии"]

    # A connection left open by somebody does not stand in the way.
    held = create_async_engine(postgres.url, poolclass=NullPool)
    connection = await held.connect()
    await postgres.restore(dump)
    await connection.invalidate()
    await held.dispose()
    assert await _notes(postgres) == ["до копии"]
    assert not {"clern_restore", "clern_previous"} & await _databases(postgres)

    async with create_async_engine(postgres.url, poolclass=NullPool).begin() as cleanup:
        await cleanup.execute(text("DROP TABLE restore_notes"))


async def test_a_failed_dump_raises_and_leaves_nothing(cluster: Cluster, tmp_path: Path) -> None:
    folder = tmp_path / "dumps"
    folder.mkdir()
    folder.chmod(0o500)  # pg_dump cannot create its file here
    try:
        with pytest.raises(PostgresError, match="pg_dump failed") as failure:
            await cluster.postgres.dump(folder / "clern.dump")
    finally:
        folder.chmod(0o700)
    assert list(folder.iterdir()) == []
    assert cluster.paths.postgres_password.read_text().strip() not in str(failure.value)


async def test_the_password_stays_out_of_commands_logs_and_repr(cluster: Cluster) -> None:
    password = cluster.paths.postgres_password.read_text().strip()
    assert password not in repr(cluster.postgres)
    assert cluster.first_start
    for command in cluster.first_start:
        assert all(password not in arg for arg in command.argv), command.argv
        # initdb reads it from the password file; pg_ctl and the server never get it.
        assert command.env is None or "PGPASSWORD" not in command.env, command.argv
    assert password not in cluster.paths.log("postgres").read_text()


async def test_the_application_schema_migrates_on_this_cluster(cluster: Cluster) -> None:
    env = {**os.environ, "CLERN_DATABASE_URL": cluster.postgres.url}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "upgrade",
        "head",
        cwd=REPO_ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    async with asyncio.timeout(120):
        output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()
    assert await _scalar(cluster.postgres.url, "SELECT count(*) FROM alembic_version") == 1


# -- clusters of their own ----------------------------------------------------------------


@pytest.mark.usefixtures("binaries")
async def test_two_first_starts_at_once_make_one_cluster_and_one_server(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _free_port())
    first, second = Postgres(settings.paths, settings), Postgres(settings.paths, settings)
    try:
        await asyncio.gather(first.start(), second.start())
        assert (first.port, first.url) == (second.port, second.url)
        assert await first.healthy()
        # Whoever started it, either can stop it.
        await second.stop()
        assert not await first.healthy()
        assert not (settings.paths.postgres_data / "postmaster.pid").exists()
    finally:
        await first.stop()


# -- without a server: refusals, the search for binaries, initdb without ICU -------------


def _fake_binaries(directory: Path, version: str) -> Path:
    """A directory whose programs only answer `--version`."""
    directory.mkdir(parents=True)
    for name in postgres_module.PROGRAMS:
        program = directory / name
        program.write_text(f'#!/bin/sh\necho "{name} (PostgreSQL) {version} (Homebrew)"\n')
        program.chmod(0o755)
    return directory


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


async def test_a_database_without_its_password_file_is_left_alone(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _free_port(), postgres_bin=tmp_path / "no binaries")
    data = settings.paths.postgres_data
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("16\n")
    (data / "postgresql.conf").write_text("# theirs\n")
    before = _snapshot(data)

    with pytest.raises(PostgresError, match=r"password file .* is missing"):
        await Postgres(settings.paths, settings).start()
    assert _snapshot(data) == before
    assert not settings.paths.postgres_password.exists()


async def test_a_database_of_a_version_that_is_not_installed_is_left_alone(
    tmp_path: Path,
) -> None:
    bin_dir = _fake_binaries(tmp_path / "pg 17" / "bin", "17.2")
    settings = _settings(tmp_path, _free_port(), postgres_bin=bin_dir)
    data = settings.paths.postgres_data
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("15\n")
    settings.paths.postgres_password.write_text("kept")
    before = _snapshot(data)

    with pytest.raises(
        PostgresError, match=r"PostgreSQL 15, which is not installed.*postgresql@15"
    ):
        await Postgres(settings.paths, settings).start()
    assert _snapshot(data) == before
    assert settings.paths.postgres_password.read_text() == "kept"


async def test_a_directory_that_is_not_a_cluster_is_left_alone(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _free_port(), postgres_bin=tmp_path / "no binaries")
    data = settings.paths.postgres_data
    data.mkdir(parents=True)
    (data / "photo.jpg").write_bytes(b"\xff\xd8")
    settings.paths.postgres_password.write_text("kept")

    with pytest.raises(PostgresError, match="not a PostgreSQL database cluster"):
        await Postgres(settings.paths, settings).start()
    assert _snapshot(data) == {"photo.jpg": b"\xff\xd8"}


async def test_without_postgresql_start_says_what_to_install(tmp_path: Path) -> None:
    empty = tmp_path / "empty bin"
    empty.mkdir()
    settings = _settings(tmp_path, _free_port(), postgres_bin=empty)

    with pytest.raises(PostgresError, match="brew install postgresql@16"):
        await Postgres(settings.paths, settings).start()
    assert not settings.paths.postgres_data.exists()
    assert not settings.paths.postgres_password.exists()


async def test_homebrew_is_searched_newest_first_and_an_old_cluster_gets_its_own_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opt = tmp_path / "homebrew opt"
    for formula, version in (("15", "15.19"), ("17", "17.2"), ("16", "16.13")):
        _fake_binaries(opt / f"postgresql@{formula}" / "bin", version)
    monkeypatch.setattr(postgres_module, "HOMEBREW_PREFIXES", (opt, tmp_path / "missing"))
    monkeypatch.setenv("PATH", str(tmp_path / "missing"))

    newest = await find_binaries(None)
    assert (newest.major, newest.directory) == ("17", opt / "postgresql@17" / "bin")
    old = await find_binaries(None, "15")
    assert (old.major, old.directory) == ("15", opt / "postgresql@15" / "bin")


async def test_a_new_cluster_needs_a_recent_postgresql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opt = tmp_path / "opt"
    _fake_binaries(opt / "postgresql@15" / "bin", "15.19")
    monkeypatch.setattr(postgres_module, "HOMEBREW_PREFIXES", (opt,))
    monkeypatch.setenv("PATH", str(tmp_path / "missing"))

    with pytest.raises(PostgresError, match=r"16 or newer is needed, found only 15.*@16"):
        await find_binaries(None)
    monkeypatch.setattr(postgres_module, "HOMEBREW_PREFIXES", (tmp_path / "missing",))
    with pytest.raises(PostgresError, match=r"not found in Homebrew.*brew install postgresql@16"):
        await find_binaries(None)


async def test_stop_without_a_cluster_does_nothing(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _free_port())
    postgres = Postgres(settings.paths, settings)
    assert not await postgres.healthy()
    await postgres.stop()
    assert not settings.paths.home.exists()
    with pytest.raises(PostgresError, match="not started"):
        await postgres.dump(tmp_path / "clern.dump")


_INITDB_WITHOUT_ICU = """#!/bin/sh
echo "$@" >> "$(dirname "$0")/initdb.calls"
previous=""
for arg in "$@"; do
    [ "$previous" = "-D" ] && data="$arg"
    previous="$arg"
    if [ "$arg" = "--locale-provider=icu" ]; then
        echo "initdb: error: ICU is not supported in this build" >&2
        exit 1
    fi
done
mkdir -p "$data"
echo 16 > "$data/PG_VERSION"
echo "# initdb's own" > "$data/postgresql.conf"
"""


async def test_without_icu_the_cluster_falls_back_to_the_c_locale(tmp_path: Path) -> None:
    bin_dir = _fake_binaries(tmp_path / "bin", "16.13")
    (bin_dir / "initdb").write_text(_INITDB_WITHOUT_ICU)
    settings = _settings(tmp_path, _free_port(), postgres_bin=bin_dir)
    paths = settings.paths
    paths.ensure()
    (paths.home / "postgres.new").mkdir()  # an earlier first start that did not finish
    (paths.home / "postgres.new" / "half-done").write_text("")

    postgres = Postgres(paths, settings)
    await postgres._create_cluster(await find_binaries(bin_dir))

    first, second = (bin_dir / "initdb.calls").read_text().splitlines()
    assert "--locale-provider=icu" in first
    assert "--locale-provider" not in second
    assert "--locale=C" in second
    assert "--auth=scram-sha-256" in second
    assert _snapshot(paths.postgres_data) == {
        "PG_VERSION": b"16\n",
        "postgresql.conf": b"# initdb's own\n"
        b"\n# The settings of C-lern, the application that owns this cluster.\n"
        b"include = 'clern.conf'\n",
    }
    assert not (paths.home / "postgres.new").exists()
    assert stat.S_IMODE(paths.postgres_password.stat().st_mode) == 0o600
