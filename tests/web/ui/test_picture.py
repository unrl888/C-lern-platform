"""The learner's picture: which files count as one, the address that serves it, and the
pages that show it instead of the drawn one."""

from pathlib import Path

import pytest

from clern.web.ui.picture import MAX_BYTES, find_picture, media_type

from ...services.support import FORMAT, Seeded
from .support import Start, page

PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
JPEG = b"\xff\xd8\xff\xe0" + bytes(16)
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + bytes(16)


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (WEBP, "image/webp"),
        (b"GIF89a" + bytes(10), None),
        (b"<svg xmlns='http://www.w3.org/2000/svg'>", None),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", None),
        (b"", None),
    ],
)
def test_the_kind_of_a_picture_is_told_by_its_first_bytes(head: bytes, kind: str | None) -> None:
    assert media_type(head[:12]) == kind


def test_only_an_image_file_counts_as_a_picture(tmp_path: Path) -> None:
    assert find_picture(None) is None
    assert find_picture(tmp_path / "missing.jpg") is None
    assert find_picture(tmp_path) is None  # a directory
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert find_picture(empty) is None
    text = tmp_path / "notes.jpg"
    text.write_text("not a picture, whatever the name says")
    assert find_picture(text) is None
    big = tmp_path / "big.png"
    with big.open("wb") as file:
        file.write(PNG)
        file.truncate(MAX_BYTES + 1)
    assert find_picture(big) is None

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(JPEG)
    found = find_picture(photo)
    assert found is not None
    assert (found.path, found.media_type) == (photo, "image/jpeg")
    assert found.url == f"/picture?v={found.version}"


def test_a_changed_picture_comes_under_a_new_address(tmp_path: Path) -> None:
    photo = tmp_path / "photo.png"
    photo.write_bytes(PNG)
    before = find_picture(photo)
    photo.write_bytes(PNG + b"and more")
    after = find_picture(photo)
    assert before is not None
    assert after is not None
    assert before.url != after.url


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_the_pages_show_a_picture_of_ones_own(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(JPEG)
    found = find_picture(photo)
    assert found is not None
    async with start(picture=photo) as client:
        today = await page(client, "/")
        profile = await page(client, "/stats")
        task = await page(client, f"/tasks/{seeded[FORMAT]}")
        response = await client.get(found.url)
    # Behind the page and in the day's plan; behind the page and on the learner's card.
    for shown in (today, profile):
        images = shown.find("img")
        assert [image.attrs["src"] for image in images] == [found.url, found.url]
        assert all(image.attrs["draggable"] == "false" for image in images)
        assert all(image.attrs["alt"] == "" for image in images)
    # A task is read and solved with nothing behind it.
    assert not task.find("img")
    assert response.status_code == 200
    assert response.content == JPEG
    assert response.headers["content-type"] == "image/jpeg"
    assert "immutable" in response.headers["cache-control"]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_without_a_picture_of_ones_own_the_drawn_one(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    for setting in (None, tmp_path / "missing.jpg"):
        async with start(picture=setting) as client:
            today = await page(client, "/")
            response = await client.get("/picture")
        sources = [image.attrs["src"] for image in today.find("img")]
        assert len(sources) == 2
        assert all(source.startswith("/static/img/dusk.svg?v=") for source in sources)
        assert response.status_code == 404
