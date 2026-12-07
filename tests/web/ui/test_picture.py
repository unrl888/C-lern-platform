"""Pictures of one's own: which files count as one, the addresses that serve them, the
profile's cover, which shows the learner's picture or else what is behind the pages, and
the photo that stands behind the pages instead of the valley."""

from pathlib import Path

import pytest

from clern.web.ui import wording
from clern.web.ui.picture import BACKDROP_URL, MAX_BYTES, find_picture, media_type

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
    behind = find_picture(photo, BACKDROP_URL)
    assert behind is not None
    assert behind.url == f"/backdrop?v={found.version}"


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
    # On the cover of the learner's card, and nowhere else: behind the pages is the valley.
    (image,) = profile.find("img")
    assert image.attrs == {"src": found.url, "alt": "", "draggable": "false"}
    assert not profile.find(class_="profile__cover--world")
    assert not today.find("img")
    assert not task.find("img")
    assert response.status_code == 200
    assert response.content == JPEG
    assert response.headers["content-type"] == "image/jpeg"
    assert "immutable" in response.headers["cache-control"]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_without_a_picture_of_ones_own_the_valley(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    for setting in (None, tmp_path / "missing.jpg"):
        async with start(picture=setting) as client:
            profile = await page(client, "/stats")
            response = await client.get("/picture")
        assert not profile.find("img")
        assert profile.find("div", class_="profile__cover--world")
        assert response.status_code == 404


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_a_photo_of_ones_own_stands_behind_the_pages(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    photo = tmp_path / "backdrop.png"
    photo.write_bytes(PNG)
    found = find_picture(photo, BACKDROP_URL)
    assert found is not None
    async with start(backdrop=photo) as client:
        today = await page(client, "/")
        profile = await page(client, "/stats")
        task = await page(client, f"/tasks/{seeded[FORMAT]}")
        response = await client.get(found.url)
    for shown in (today, profile, task):
        (world,) = shown.find("div", class_="world")
        assert world.attrs["class"].split() == ["world", "world--photo"]
        (image,) = shown.find("img", class_="world__photo")
        assert image.attrs == {
            "class": "world__photo",
            "src": found.url,
            "alt": "",
            "draggable": "false",
            "decoding": "sync",
        }
        # The valley and all that moves on it are gone.
        assert not shown.find(class_="world__stage")
    # The valley's name is not said over a photo; without a picture of one's own the
    # cover shows the photo.
    assert wording.WORLD_PLACE not in today.text
    (cover,) = profile.find("div", class_="profile__cover")
    assert "profile__cover--world" not in cover.attrs["class"].split()
    (on_cover,) = [image for image in profile.find("img") if "class" not in image.attrs]
    assert on_cover.attrs["src"] == found.url
    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert "immutable" in response.headers["cache-control"]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_the_learners_picture_still_goes_on_the_cover_over_a_photo(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    own = tmp_path / "me.jpg"
    own.write_bytes(JPEG)
    behind = tmp_path / "backdrop.webp"
    behind.write_bytes(WEBP)
    picture = find_picture(own)
    assert picture is not None
    async with start(picture=own, backdrop=behind) as client:
        profile = await page(client, "/stats")
    (on_cover,) = [image for image in profile.find("img") if "class" not in image.attrs]
    assert on_cover.attrs["src"] == picture.url
    assert profile.find("img", class_="world__photo")


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_without_a_photo_the_valley_stands_behind_the_pages(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    for setting in (None, tmp_path / "missing.png"):
        async with start(backdrop=setting) as client:
            today = await page(client, "/")
            response = await client.get(BACKDROP_URL)
        (world,) = today.find("div", class_="world")
        assert world.attrs["class"] == "world"
        assert today.find(class_="world__stage")
        assert not today.find("img")
        assert wording.WORLD_PLACE in today.text
        assert response.status_code == 404
