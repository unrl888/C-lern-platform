"""The settings page: the gallery of what can stand behind the pages (the valley and the
photos of the folder), and the forms that choose, add, blur and delete a photo. Each
change goes back to the page with a 303 and is written in the journal; one that changes
nothing is not."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from clern.db import models as db
from clern.web.ui import backdrops
from clern.web.ui.backdrops import Choice
from clern.web.ui.picture import MAX_BYTES

from ...services.support import Seeded
from .photos import photo_bytes
from .support import Factory, Page, Start, page, parse, post_form
from .test_motion import GLASS, MOVING, tree

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

CHOOSE = "/settings/backdrop/choose"
BLUR = "/settings/backdrop/blur"
DELETE = "/settings/backdrop/delete"
UPLOAD = "/settings/backdrop/upload"


async def events(factory: Factory) -> list[dict[str, Any]]:
    async with factory() as session:
        query = (
            select(db.Event.payload)
            .where(db.Event.kind == "backdrop_changed")
            .order_by(db.Event.id)
        )
        return list((await session.scalars(query)).all())


def tiles(found: Page) -> list[tuple[str, bool]]:
    """The gallery: each tile's photo ('' for the valley) and whether it is the current one."""
    return [
        (button.attrs["value"], button.attrs.get("aria-current") == "true")
        for button in found.find("button", class_="backdrop__choose")
    ]


def behind(found: Page) -> str | None:
    """The address of the photo behind the page; None: the valley."""
    images = found.find("img", class_="world__photo")
    return images[0].attrs["src"] if images else None


def message(found: Page) -> str:
    (shown,) = found.find("p", class_="message")
    assert shown.attrs["role"] == "alert"
    return found.text


def put(folder: Path, name: str, data: bytes | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(photo_bytes() if data is None else data)
    return path


async def upload(
    client: httpx.AsyncClient, name: str, data: bytes, kind: str = "image/jpeg"
) -> httpx.Response:
    return await client.post(UPLOAD, files={"photo": (name, data, kind)})


def refused(response: httpx.Response, status: int) -> Page:
    """A refusal: the settings page again, with the reason."""
    assert response.status_code == status, (response.status_code, response.text[:2000])
    found = parse(response.text)
    assert found.find("h1")
    assert "Настройки" in found.text
    return found


def back(response: httpx.Response) -> None:
    assert response.status_code == 303, (response.status_code, response.text[:2000])
    assert response.headers["location"] == "/settings"


# --------------------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------------------


async def test_the_page_shows_the_valley_and_the_photos(
    start: Start, seeded: Seeded, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    async with start(backdrops_dir=folder) as client:
        empty = await page(client, "/settings")
        put(folder, "sea.jpg")
        put(folder, "forest.png", photo_bytes("PNG"))
        put(folder, "notes.txt", b"not a photo")
        backdrops.write_choice(folder, Choice("sea.jpg"))
        found = await page(client, "/settings")
        shapes = await tree(client, "/settings")
    # Nothing in the folder (not even the folder): the valley alone, and it is current.
    assert tiles(empty) == [("", True)]
    assert not empty.find("input", type="range")
    assert empty.find("input", type="file", name="photo")
    # The menu leads here and says so.
    assert empty.find("a", class_="menu__link", href="/settings", aria_current="page")
    # The valley first, then the photos by name; the one behind the pages is marked.
    assert tiles(found) == [("", False), ("forest.png", False), ("sea.jpg", True)]
    (mark,) = found.find("span", class_="backdrop__mark")
    assert "Сейчас" in found.text
    assert mark.attrs == {"class": "backdrop__mark"}
    sea = backdrops.find_photo(folder, "sea.jpg")
    assert sea is not None
    thumbs = found.find("img", class_="backdrop__picture")
    assert [image.attrs["src"] for image in thumbs][1] == sea.thumb_url
    for image in found.find("img"):
        assert image.attrs["draggable"] == "false"
    (blur,) = found.find("input", type="range")
    assert (blur.attrs["min"], blur.attrs["max"], blur.attrs["value"]) == ("0", "40", "6")
    deletes = found.find("button", class_="backdrop__delete")
    assert [button.attrs["value"] for button in deletes] == ["forest.png", "sea.jpg"]
    assert {button.attrs["formaction"] for button in deletes} == {DELETE}
    (form,) = found.find("form", action=UPLOAD)
    assert form.attrs["enctype"] == "multipart/form-data"
    (file,) = found.find("input", type="file")
    assert file.attrs["accept"] == "image/png,image/jpeg,image/webp"
    assert str(folder) in found.text
    # The policy: no inline script, style or handler; the page's script is a file.
    for shown in (empty, found):
        assert shown.inline_scripts == []
        assert shown.event_handlers() == []
        assert shown.style_attributes() == []
        assert shown.style_elements == 0
        assert any(
            script.attrs.get("src", "").startswith("/static/js/settings.js?v=")
            for script in shown.find("script")
        )
    # No glass inside glass, nor inside what moves as the page opens.
    for node in shapes.nodes:
        if node.classes & GLASS:
            assert not [a for a in node.ancestors() if a.classes & (GLASS | MOVING)]


async def test_a_photo_or_the_valley_is_chosen(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg")
    put(folder, "lake.png", photo_bytes("PNG"))
    put(tmp_path, "secret.jpg")
    async with start(backdrops_dir=folder) as client:
        back(await post_form(client, CHOOSE, {"photo": "sea.jpg"}))
        chosen = await page(client, "/settings")
        today = await page(client, "/")
        back(await post_form(client, CHOOSE, {"photo": "sea.jpg"}))  # it already is
        back(await post_form(client, CHOOSE, {"photo": ""}))
        valley = await page(client, "/settings")
        back(await post_form(client, CHOOSE, {"photo": ""}))  # it already is
        missing = refused(await post_form(client, CHOOSE, {"photo": "gone.jpg"}), 404)
        outside = refused(await post_form(client, CHOOSE, {"photo": "../secret.jpg"}), 404)
        hidden = refused(await post_form(client, CHOOSE, {"photo": ".backdrop.json"}), 404)
        damaged = await post_form(client, CHOOSE, {"other": "x"})
    current = backdrops.current(folder)
    assert current is None
    sea = backdrops.find_photo(folder, "sea.jpg")
    assert sea is not None
    expected = backdrops.Backdrop(sea, backdrops.DEFAULT_LEVEL)
    assert tiles(chosen) == [("", False), ("lake.png", False), ("sea.jpg", True)]
    assert behind(chosen) == behind(today) == expected.url
    # Made at once (nothing asked for it), so that the next page shows it without waiting.
    assert [path.name.rsplit("-", 1)[1] for path in (folder / ".cache").iterdir()] == ["b6.webp"]
    assert tiles(valley)[0] == ("", True)
    assert behind(valley) is None
    assert "Этого фото уже нет в папке" in message(missing)
    for found in (outside, hidden):
        assert "Этого фото уже нет в папке" in message(found)
    assert damaged.status_code == 400
    assert await events(session_factory) == [
        {"action": "chosen", "photo": "sea.jpg", "blur": 6},
        {"action": "chosen", "photo": None, "blur": None},
    ]


async def test_the_blur_is_set_for_each_photo(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    put(folder, "sea.jpg", photo_bytes("JPEG", (320, 200)))
    put(folder, "lake.jpg")
    async with start(backdrops_dir=folder) as client:
        valley = refused(await post_form(client, BLUR, {"blur": "10"}), 409)
        back(await post_form(client, CHOOSE, {"photo": "sea.jpg"}))
        first = behind(await page(client, "/"))
        back(await post_form(client, BLUR, {"blur": "12"}))
        second = await page(client, "/settings")
        back(await post_form(client, BLUR, {"blur": "12"}))  # it already is
        too_much = refused(await post_form(client, BLUR, {"blur": "41"}), 422)
        damaged = [await post_form(client, BLUR, {"blur": value}) for value in ("", "-1", "1e3")]
        # Another photo has a level of its own; the first one keeps its.
        back(await post_form(client, CHOOSE, {"photo": "lake.jpg"}))
        lake = await page(client, "/settings")
        back(await post_form(client, CHOOSE, {"photo": "sea.jpg"}))
        again = await page(client, "/settings")
        back(await post_form(client, BLUR, {"blur": "0"}))
        sharp = await page(client, "/settings")
        original = await client.get(behind(sharp) or "")
    assert "Размытие бывает только у фото" in message(valley)
    assert first is not None
    assert behind(second) not in (None, first)
    (value,) = second.find("input", type="range")
    assert value.attrs["value"] == "12"
    assert "от 0 до 40" in message(too_much)
    assert [response.status_code for response in damaged] == [400, 400, 400]
    assert lake.find("input", type="range")[0].attrs["value"] == "6"
    assert again.find("input", type="range")[0].attrs["value"] == "12"
    assert behind(again) == behind(second)
    # At 0 the photo itself stands behind the pages.
    assert original.status_code == 200
    assert original.content == (folder / "sea.jpg").read_bytes()
    assert await events(session_factory) == [
        {"action": "chosen", "photo": "sea.jpg", "blur": 6},
        {"action": "blurred", "photo": "sea.jpg", "blur": 12},
        {"action": "chosen", "photo": "lake.jpg", "blur": 6},
        {"action": "chosen", "photo": "sea.jpg", "blur": 12},
        {"action": "blurred", "photo": "sea.jpg", "blur": 0},
    ]


async def test_an_uploaded_photo_is_kept_under_a_name_of_its_own(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "not-made-yet" / "backdrops"
    first = photo_bytes("JPEG", (90, 60))
    second = photo_bytes("JPEG", (60, 90))
    async with start(backdrops_dir=folder) as client:
        back(await upload(client, "Мой отпуск!.JPG", first))
        back(await upload(client, "Мой отпуск!.JPG", second))
        back(await upload(client, "../../evil.png", photo_bytes("PNG"), "image/png"))
        back(await upload(client, ".hidden.webp", photo_bytes("WEBP"), "image/webp"))
        back(await upload(client, "?!.webp", photo_bytes("WEBP"), "image/webp"))
        found = await page(client, "/settings")
    names = ["photo.webp", "evil.png", "hidden.webp", "Мой-отпуск-2.jpg", "Мой-отпуск.jpg"]
    assert sorted(photo.name for photo in backdrops.list_photos(folder)) == sorted(names)
    # Never one over another.
    assert (folder / "Мой-отпуск.jpg").read_bytes() == first
    assert (folder / "Мой-отпуск-2.jpg").read_bytes() == second
    assert not (tmp_path / "not-made-yet" / "evil.png").exists()
    # The last one stands behind the pages; each got its thumbnail and blurred copy at once.
    assert tiles(found) == [
        ("", False),
        ("evil.png", False),
        ("hidden.webp", False),
        ("photo.webp", True),
        ("Мой-отпуск-2.jpg", False),
        ("Мой-отпуск.jpg", False),
    ]
    copies = sorted(path.name.rsplit("-", 1)[1] for path in (folder / ".cache").iterdir())
    assert copies == ["b6.webp"] * 5 + ["thumb.webp"] * 5
    uploaded = ["Мой-отпуск.jpg", "Мой-отпуск-2.jpg", "evil.png", "hidden.webp", "photo.webp"]
    assert await events(session_factory) == [
        {"action": "uploaded", "photo": name, "blur": 6} for name in uploaded
    ]


async def test_an_upload_that_is_not_a_photo_is_refused(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    async with start(backdrops_dir=folder) as client:
        text = refused(await upload(client, "photo.jpg", b"just some text", "image/jpeg"), 415)
        svg = refused(await upload(client, "a.svg", b"<svg xmlns='x'/>", "image/svg+xml"), 415)
        empty = refused(await upload(client, "", b"", "application/octet-stream"), 422)
        broken = refused(await upload(client, "b.jpg", b"\xff\xd8\xff\xe0" + bytes(300)), 422)
        no_file = refused(await client.post(UPLOAD, data={"photo": "x"}), 415)
        fine = await upload(client, "c.png", photo_bytes("PNG"))
        foreign = await client.post(
            UPLOAD,
            files={"photo": ("d.png", photo_bytes("PNG"), "image/png")},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
    assert "Это не картинка" in message(text)
    assert "Это не картинка" in message(svg)
    assert "Выберите файл" in message(empty)
    assert "файл повреждён" in message(broken)
    assert "Не получилось принять файл" in message(no_file)
    back(fine)
    assert foreign.status_code == 403
    assert [photo.name for photo in backdrops.list_photos(folder)] == ["c.png"]
    assert await events(session_factory) == [{"action": "uploaded", "photo": "c.png", "blur": 6}]


async def test_a_photo_of_16_mb_is_taken_and_nothing_bigger(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    small = photo_bytes("PNG", (40, 30))
    # A PNG ends with its IEND chunk: what follows is not read, the file is still whole.
    biggest = small + bytes(MAX_BYTES - len(small))
    async with start(backdrops_dir=folder) as client:
        too_big = refused(await upload(client, "big.png", biggest + b"\0", "image/png"), 413)
        far_too_big = refused(
            await upload(client, "huge.png", biggest + bytes(MAX_BYTES // 8), "image/png"), 413
        )
        back(await upload(client, "biggest.png", biggest, "image/png"))
    assert "Фото больше 16" in message(too_big)
    assert "Фото больше 16" in message(far_too_big)
    assert [photo.name for photo in backdrops.list_photos(folder)] == ["biggest.png"]
    assert (folder / "biggest.png").stat().st_size == MAX_BYTES
    assert len(await events(session_factory)) == 1


async def test_a_deleted_photo_is_moved_aside(
    start: Start, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    folder = tmp_path / "backdrops"
    first = photo_bytes("JPEG", (90, 60))
    put(folder, "sea.jpg", first)
    put(folder, "lake.jpg")
    put(tmp_path, "secret.jpg")
    async with start(backdrops_dir=folder) as client:
        back(await post_form(client, CHOOSE, {"photo": "sea.jpg"}))
        back(await post_form(client, BLUR, {"blur": "9"}))
        back(await post_form(client, DELETE, {"photo": "lake.jpg"}))  # not the current one
        kept = await page(client, "/settings")
        back(await post_form(client, DELETE, {"photo": "sea.jpg"}))
        gone = await page(client, "/settings")
        again = refused(await post_form(client, DELETE, {"photo": "sea.jpg"}), 404)
        outside = refused(await post_form(client, DELETE, {"photo": "../secret.jpg"}), 404)
        damaged = await post_form(client, DELETE, {"photo": ""})
        # A new photo of the same name, deleted in turn, does not take the old one's place.
        put(folder, "sea.jpg")
        back(await post_form(client, DELETE, {"photo": "sea.jpg"}))
    assert tiles(kept) == [("", False), ("sea.jpg", True)]
    assert tiles(gone) == [("", True)]
    assert behind(gone) is None
    assert "Этого фото уже нет в папке" in message(again)
    assert "Этого фото уже нет в папке" in message(outside)
    assert damaged.status_code == 400
    assert (tmp_path / "secret.jpg").exists()
    trash = folder / ".deleted"
    assert sorted(path.name for path in trash.iterdir()) == ["lake.jpg", "sea-2.jpg", "sea.jpg"]
    assert (trash / "sea.jpg").read_bytes() == first
    assert backdrops.list_photos(folder) == []
    # Its copies are gone; the choice forgets it.
    assert not list((folder / ".cache").iterdir())
    assert backdrops.read_choice(folder) == Choice()
    assert await events(session_factory) == [
        {"action": "chosen", "photo": "sea.jpg", "blur": 6},
        {"action": "blurred", "photo": "sea.jpg", "blur": 9},
        {"action": "deleted", "photo": "lake.jpg", "blur": None},
        {"action": "deleted", "photo": "sea.jpg", "blur": None},
        {"action": "deleted", "photo": "sea.jpg", "blur": None},
    ]
