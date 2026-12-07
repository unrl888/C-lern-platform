import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from clern.config import Settings, get_settings


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Hide the developer's CLERN_* variables and .env, and reset the settings cache."""
    for name in list(os.environ):
        if name.startswith("CLERN_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_defaults_are_safe_for_local_development() -> None:
    settings = Settings()

    assert settings.env == "dev"
    assert settings.debug is False
    assert settings.host == "127.0.0.1"
    assert settings.port == 8765
    assert settings.database_url == "postgresql+asyncpg://clern:clern@127.0.0.1:54329/clern"
    assert settings.log_level == "INFO"
    assert settings.log_json is False
    assert settings.content_dir == Path("content")
    assert settings.learner_name == ""
    assert settings.picture is None
    assert settings.backdrops_dir == Path("local/backdrops")


def test_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_ENV", "prod")
    monkeypatch.setenv("CLERN_DEBUG", "true")
    monkeypatch.setenv("CLERN_HOST", "0.0.0.0")
    monkeypatch.setenv("CLERN_PORT", "9000")
    monkeypatch.setenv("CLERN_DATABASE_URL", "postgresql+asyncpg://u:p@db:5432/x")
    monkeypatch.setenv("CLERN_LOG_LEVEL", "warning")
    monkeypatch.setenv("CLERN_CONTENT_DIR", "/srv/content")
    monkeypatch.setenv("CLERN_LEARNER_NAME", "  Алекс ")

    settings = Settings()

    assert settings.env == "prod"
    assert settings.debug is True
    assert settings.host == "0.0.0.0"
    assert settings.port == 9000
    assert settings.database_url == "postgresql+asyncpg://u:p@db:5432/x"
    assert settings.log_level == "WARNING"
    assert settings.content_dir == Path("/srv/content")
    assert settings.learner_name == "Алекс"


@pytest.mark.parametrize(
    ("env", "log_json", "expected"),
    [
        ("dev", None, False),
        ("prod", None, True),
        ("prod", "false", False),
        ("dev", "true", True),
    ],
)
def test_log_json_defaults_to_env_and_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch, env: str, log_json: str | None, expected: bool
) -> None:
    monkeypatch.setenv("CLERN_ENV", env)
    if log_json is not None:
        monkeypatch.setenv("CLERN_LOG_JSON", log_json)

    assert Settings().log_json is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("local/picture.jpg", Path("local/picture.jpg")),
        (" /srv/me.png ", Path("/srv/me.png")),
        ("~/Pictures/me.webp", Path.home() / "Pictures/me.webp"),
        ("", None),
        ("   ", None),
    ],
)
def test_reads_the_picture_path(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: Path | None
) -> None:
    monkeypatch.setenv("CLERN_PICTURE", value)

    assert Settings().picture == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/srv/photos", Path("/srv/photos")),
        (" pictures/behind ", Path("pictures/behind")),
        ("~/Pictures/clern", Path.home() / "Pictures/clern"),
        ("", Path("local/backdrops")),
        ("   ", Path("local/backdrops")),
    ],
)
def test_reads_the_folder_of_photos_behind_the_pages(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: Path
) -> None:
    monkeypatch.setenv("CLERN_BACKDROPS_DIR", value)

    assert Settings().backdrops_dir == expected


def test_the_old_single_photo_setting_does_no_harm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_BACKDROP", "local/backdrop.jpg")

    assert not hasattr(Settings(), "backdrop")


def test_reads_dotenv_and_environment_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("CLERN_PORT=9100\nCLERN_LOG_LEVEL=DEBUG\nOTHER_TOOL=1\n")
    monkeypatch.setenv("CLERN_PORT", "9200")

    settings = Settings()

    assert settings.log_level == "DEBUG"
    assert settings.port == 9200


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CLERN_ENV", "staging"),
        ("CLERN_PORT", "0"),
        ("CLERN_LOG_LEVEL", "LOUD"),
        ("CLERN_LEARNER_NAME", "a" * 61),
    ],
)
def test_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        Settings()


def test_database_url_is_kept_out_of_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_DATABASE_URL", "postgresql+asyncpg://u:hunter2@db/x")

    assert "hunter2" not in repr(Settings())


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    monkeypatch.setenv("CLERN_PORT", "9300")

    assert get_settings() is first
    get_settings.cache_clear()
    assert get_settings().port == 9300
