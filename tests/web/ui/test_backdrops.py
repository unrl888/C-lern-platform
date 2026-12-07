"""Photos behind the pages: the folder they lie in, the choice among them, the blurred
copies and thumbnails Pillow makes, and the addresses that serve them."""

import os
from pathlib import Path

import pytest
from PIL import Image

from clern.web.ui import backdrops, wording
from clern.web.ui.backdrops import Backdrop, Choice
from clern.web.ui.picture import MAX_BYTES

from ...services.support import FORMAT, Seeded
from .photos import photo_bytes
from .support import Start, page

RED = (220, 40, 30)


def put(folder: Path, name: str, data: bytes | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(photo_bytes() if data is None else data)
    return path


def chosen(folder: Path) -> Backdrop:
    found = backdrops.current(folder)
    assert found is not None
    return found


def near(color: tuple[int, ...], expected: tuple[int, int, int]) -> bool:
    return all(abs(a - b) < 40 for a, b in zip(color, expected, strict=False))


# --------------------------------------------------------------------------------------
# The folder and the choice
# --------------------------------------------------------------------------------------


def test_the_folder_lists_its_photos_only(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    assert backdrops.list_photos(folder) == []  # not made yet
    put(folder, "sea.jpg")
    put(folder, "Forest.png", photo_bytes("PNG"))
    put(folder, "night.webp", photo_bytes("WEBP"))
    put(folder, "renamed.gif", photo_bytes("PNG"))  # what counts is the first bytes
    put(folder, "notes.jpg", b"not a picture, whatever the name says")
    put(folder, "empty.png", b"")
    put(folder, ".hidden.jpg")
    put(folder / "sub", "inside.jpg")
    (folder / "folder.jpg").mkdir()
    with (folder / "big.png").open("wb") as file:
        file.write(photo_bytes("PNG"))
        file.truncate(MAX_BYTES + 1)
    names = [photo.name for photo in backdrops.list_photos(folder)]
    assert names == ["Forest.png", "night.webp", "renamed.gif", "sea.jpg"]
    (sea,) = [photo for photo in backdrops.list_photos(folder) if photo.name == "sea.jpg"]
    assert sea.picture.media_type == "image/jpeg"
    assert sea.url == f"/backdrops/sea.jpg?v={sea.picture.version}"
    assert sea.thumb_url == f"/backdrops/sea.jpg/thumb?v={sea.picture.version}"


def test_only_a_name_the_folder_lists_is_a_photo(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    put(tmp_path, "secret.jpg")
    put(folder, ".hidden.jpg")
    put(folder / "sub", "inside.jpg")
    assert backdrops.find_photo(folder, "sea.jpg") is not None
    for name in (
        "../secret.jpg",
        str(tmp_path / "secret.jpg"),
        "sub/inside.jpg",
        ".hidden.jpg",
        ".backdrop.json",
        "..",
        ".",
        "",
        "SEA.JPG",
        "sea.jpg/",
    ):
        assert backdrops.find_photo(folder, name) is None, name
    assert backdrops.find_photo(tmp_path / "missing", "sea.jpg") is None


def test_the_choice_is_read_again_whenever_it_changes(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    assert backdrops.read_choice(folder) == Choice()
    backdrops.write_choice(folder, Choice("sea.jpg", {"sea.jpg": 12}))
    assert backdrops.read_choice(folder) == Choice("sea.jpg", {"sea.jpg": 12})
    # Written whole into a new file: the same length, the same moment, still seen.
    backdrops.write_choice(folder, Choice("sea.jpg", {"sea.jpg": 13}))
    assert backdrops.read_choice(folder).level("sea.jpg") == 13
    assert backdrops.read_choice(folder).level("other.jpg") == backdrops.DEFAULT_LEVEL
    assert [path.name for path in folder.iterdir()] == [".backdrop.json"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", Choice()),
        ("{not json", Choice()),
        ("\xff\xfe", Choice()),
        ('["sea.jpg"]', Choice()),
        ('{"photo": 5}', Choice()),
        ('{"photo": "sea.jpg", "blur": [6]}', Choice()),
        ('{"photo": "sea.jpg"}', Choice("sea.jpg")),
        ('{"photo": ""}', Choice()),
        (
            '{"photo": "sea.jpg", "blur": {"sea.jpg": 99, "a.jpg": true, "b.jpg": 0}}',
            Choice("sea.jpg", {"b.jpg": 0}),
        ),
    ],
)
def test_a_damaged_choice_counts_for_what_it_still_says(
    tmp_path: Path, text: str, expected: Choice
) -> None:
    (tmp_path / backdrops.CHOICE_FILE).write_text(text, "latin-1")
    assert backdrops.read_choice(tmp_path) == expected


def test_without_a_choice_or_its_photo_the_valley(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    assert backdrops.current(folder) is None  # nothing chosen
    (folder / backdrops.CHOICE_FILE).write_text("{garbled")
    assert backdrops.current(folder) is None
    backdrops.write_choice(folder, Choice("gone.jpg"))
    assert backdrops.current(folder) is None
    backdrops.write_choice(folder, Choice("sea.jpg"))
    assert chosen(folder).photo.name == "sea.jpg"
    assert chosen(folder).level == backdrops.DEFAULT_LEVEL
    (folder / "sea.jpg").unlink()
    assert backdrops.current(folder) is None


# --------------------------------------------------------------------------------------
# What Pillow makes
# --------------------------------------------------------------------------------------


def test_the_blurred_copy_is_a_webp_no_longer_than_2560(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "wide.jpg", photo_bytes("JPEG", (3000, 2000)))
    put(folder, "small.png", photo_bytes("PNG", (300, 200)))
    backdrops.write_choice(folder, Choice("wide.jpg"))
    path, kind = backdrops.shown(folder, chosen(folder))
    assert kind == "image/webp"
    assert path.parent == folder / ".cache"
    with Image.open(path) as image:
        assert (image.format, image.size) == ("WEBP", (2560, 1707))
    # A small photo is never made bigger.
    backdrops.write_choice(folder, Choice("small.png"))
    path, _ = backdrops.shown(folder, chosen(folder))
    with Image.open(path) as image:
        assert image.size == (300, 200)
    # Level 0: the photo itself.
    backdrops.write_choice(folder, Choice("small.png", {"small.png": 0}))
    assert backdrops.shown(folder, chosen(folder)) == (folder / "small.png", "image/png")


def test_a_photo_is_turned_as_its_exif_says(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    # Stored lying on its side, 40 × 20; shown turned a quarter clockwise: 20 × 40, the red
    # half (left as stored) on top.
    put(folder, "turned.jpg", photo_bytes("JPEG", (40, 20), orientation=6))
    backdrops.write_choice(folder, Choice("turned.jpg", {"turned.jpg": 1}))
    photo = chosen(folder).photo
    blurred, _ = backdrops.shown(folder, chosen(folder))
    thumb, kind = backdrops.thumbnail(folder, photo)
    assert kind == "image/webp"
    for path in (blurred, thumb):
        with Image.open(path) as image:
            assert image.size == (20, 40)
            rgb = image.convert("RGB")
            assert near(rgb.getpixel((10, 5)), RED), path


def test_a_thumbnail_is_480_wide_at_most(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "wide.webp", photo_bytes("WEBP", (1600, 900)))
    put(folder, "tall.png", photo_bytes("PNG", (600, 2400)))
    sizes = {}
    for photo in backdrops.list_photos(folder):
        path, kind = backdrops.thumbnail(folder, photo)
        assert kind == "image/webp"
        with Image.open(path) as image:
            sizes[photo.name] = image.size
    assert sizes == {"wide.webp": (480, 270), "tall.png": (240, 960)}


def test_a_new_level_or_photo_comes_under_a_new_address(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    put(folder, "copy.jpg")
    os.utime(folder / "copy.jpg", ns=(0, 0))
    os.utime(folder / "sea.jpg", ns=(0, 0))
    backdrops.write_choice(folder, Choice("sea.jpg"))
    first = chosen(folder)
    assert first.url == f"/backdrop?v={first.version}"
    backdrops.write_choice(folder, Choice("sea.jpg", {"sea.jpg": 7}))
    second = chosen(folder)
    # Another file that happens to have the same size and time is another address still.
    backdrops.write_choice(folder, Choice("copy.jpg", {"copy.jpg": 7}))
    third = chosen(folder)
    put(folder, "copy.jpg", photo_bytes(size=(80, 50)))
    fourth = chosen(folder)
    assert len({first.url, second.url, third.url, fourth.url}) == 4


def test_a_photos_older_copies_are_removed(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    put(folder, "lake.jpg")
    for name, level in (("lake.jpg", 3), ("sea.jpg", 6), ("sea.jpg", 12)):
        backdrops.write_choice(folder, Choice(name, {name: level}))
        backdrops.shown(folder, chosen(folder))
        backdrops.thumbnail(folder, chosen(folder).photo)
    put(folder, "sea.jpg", photo_bytes(size=(80, 50)))  # the photo itself changes
    backdrops.shown(folder, chosen(folder))
    backdrops.thumbnail(folder, chosen(folder).photo)
    names = sorted(path.name.split("-", 2)[2] for path in (folder / ".cache").iterdir())
    # Of the sea: the copy at its level and the thumbnail, of its new version only; the
    # lake keeps its own.
    assert names == ["b12.webp", "b3.webp", "thumb.webp", "thumb.webp"]


def test_a_photo_pillow_cannot_read_is_shown_as_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "broken.jpg", b"\xff\xd8\xff\xe0" + bytes(200))
    backdrops.write_choice(folder, Choice("broken.jpg"))
    backdrop = chosen(folder)
    assert backdrops.shown(folder, backdrop) == (folder / "broken.jpg", "image/jpeg")
    assert backdrops.thumbnail(folder, backdrop.photo) == (folder / "broken.jpg", "image/jpeg")


# --------------------------------------------------------------------------------------
# The pages and the addresses
# --------------------------------------------------------------------------------------


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_the_chosen_photo_stands_behind_the_pages(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    photo = photo_bytes("PNG", (64, 40))
    put(folder, "sea.png", photo)
    backdrops.write_choice(folder, Choice("sea.png"))
    behind = chosen(folder)
    async with start(backdrops_dir=folder) as client:
        today = await page(client, "/")
        profile = await page(client, "/stats")
        task = await page(client, f"/tasks/{seeded[FORMAT]}")
        blurred = await client.get(behind.url)
        sharp = await client.get(behind.photo.url)
        thumb = await client.get(behind.photo.thumb_url)
        stale = await client.get(f"{backdrops.URL}?v=0123")
    for shown in (today, profile, task):
        (world,) = shown.find("div", class_="world")
        assert world.attrs["class"].split() == ["world", "world--photo"]
        (image,) = shown.find("img", class_="world__photo")
        assert image.attrs == {
            "class": "world__photo",
            "src": behind.url,
            "alt": "",
            "draggable": "false",
            "decoding": "sync",
        }
        # The valley and all that moves on it are gone.
        assert not shown.find(class_="world__stage")
    # The valley's name is not said over a photo; without a picture of one's own the
    # cover shows the photo, sharp.
    assert wording.WORLD_PLACE not in today.text
    (cover,) = profile.find("div", class_="profile__cover")
    assert "profile__cover--world" not in cover.attrs["class"].split()
    (on_cover,) = [image for image in profile.find("img") if "class" not in image.attrs]
    assert on_cover.attrs == {"src": behind.photo.url, "alt": "", "draggable": "false"}
    for response, kind in ((blurred, "image/webp"), (sharp, "image/png"), (thumb, "image/webp")):
        assert response.status_code == 200
        assert response.headers["content-type"] == kind
        assert "immutable" in response.headers["cache-control"]
    assert blurred.content[8:12] == b"WEBP"
    assert sharp.content == photo
    # Asked for under a version that is not the current one: served, but not kept.
    assert stale.status_code == 200
    assert stale.headers["cache-control"] == "no-cache"


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_without_a_photo_the_valley_stands_behind_the_pages(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")

    def nothing() -> None:
        pass

    def garbled() -> None:
        (folder / backdrops.CHOICE_FILE).write_text("{garbled")

    def gone() -> None:
        backdrops.write_choice(folder, Choice("gone.jpg"))

    for setup in (nothing, garbled, gone):
        setup()
        async with start(backdrops_dir=folder) as client:
            today = await page(client, "/")
            profile = await page(client, "/stats")
            response = await client.get(backdrops.URL)
        (world,) = today.find("div", class_="world")
        assert world.attrs["class"] == "world", setup
        assert today.find(class_="world__stage")
        assert not today.find("img")
        assert wording.WORLD_PLACE in today.text
        assert profile.find("div", class_="profile__cover--world")
        assert response.status_code == 404


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_only_photos_the_folder_lists_are_served(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    put(folder, ".hidden.jpg")
    put(folder / "sub", "inside.jpg")
    put(tmp_path, "secret.jpg")
    backdrops.write_choice(folder, Choice("sea.jpg"))
    async with start(backdrops_dir=folder) as client:
        assert (await client.get("/backdrops/sea.jpg")).status_code == 200
        assert (await client.get("/backdrops/sea.jpg/thumb")).status_code == 200
        for name in (
            "..%2Fsecret.jpg",
            "%2E%2E%2Fsecret.jpg",
            "..%5Csecret.jpg",
            ".hidden.jpg",
            ".backdrop.json",
            "sub%2Finside.jpg",
            "missing.jpg",
            "%2E%2E",
        ):
            for suffix in ("", "/thumb"):
                response = await client.get(f"/backdrops/{name}{suffix}")
                assert response.status_code == 404, (name, suffix)
                assert not response.headers["content-type"].startswith("image/")
