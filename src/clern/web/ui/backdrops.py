"""Photos behind the pages instead of the valley: a folder of them, the one chosen, how
blurred it stands, and what Pillow makes of them.

The folder is `Settings.backdrops_dir` (`local/backdrops`, kept out of git: a photo whose
rights belong to someone else is not published with the code). Every PNG, JPEG or WebP
file directly in it, told by its first bytes and at most `picture.MAX_BYTES`, is a photo
to choose from; a name that starts with a dot is not. Besides the photos it holds:

- `.backdrop.json`, the choice: `{"photo": <name> or null, "blur": {<name>: <level>}}`.
  It is written whole into a new file that then takes the old one's place, and read
  again whenever it changes. Missing, damaged or naming a photo that is gone: the valley.
- `.cache/`, what Pillow makes of a photo: the blurred copy that stands behind the pages
  and the gallery's thumbnail, named by the photo, its version and the level, so that a
  changed photo or level never meets an old copy.
- `.deleted/`, deleted photos. A photo is moved there, never removed: a misclick costs
  nothing.

Blur is a level from 0 to MAX_LEVEL: about as many CSS pixels of blur as a photo gets
covering a 1920 × 1080 window. Pillow blurs the photo once; a live CSS filter over the
whole window is what WebKit draws badly. Level 0 shows the photo itself.

Everything here reads or writes the disk, and Pillow takes a moment: the routes call the
functions that change something or make a copy in a worker thread.
"""

import hashlib
import json
import os
import re
import secrets
import threading
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Final, Literal
from urllib.parse import quote

from PIL import Image, ImageFilter, ImageOps

from clern.log import get_logger
from clern.web.ui.picture import MAX_BYTES, Picture, find_picture, media_type

URL: Final = "/backdrop"
"""What stands behind the pages: the blurred copy of the chosen photo, or the photo."""
PHOTOS_URL: Final = "/backdrops"
"""`/backdrops/<name>`: a photo of the folder, sharp; `/backdrops/<name>/thumb`: its
thumbnail."""

CHOICE_FILE: Final = ".backdrop.json"
CACHE_DIR: Final = ".cache"
DELETED_DIR: Final = ".deleted"

MAX_LEVEL: Final = 40
DEFAULT_LEVEL: Final = 6
"""A photo chosen for the first time stands slightly blurred."""
WINDOW: Final = (1920, 1080)
"""The window a level is measured on, in CSS pixels."""
LONG_SIDE: Final = 2560
"""The blurred copy is at most this long: what is blurred needs no more detail."""
THUMB_BOX: Final = (480, 960)
"""A thumbnail is 480 pixels wide, or narrower for a tall photo."""
MAX_PIXELS: Final = 60_000_000
"""Larger images are not decoded: one would take gigabytes of memory."""
QUALITY: Final = 82
SUFFIXES: Final = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
STEM_LENGTH: Final = 60
WEBP: Final = "image/webp"

type Action = Literal["uploaded", "chosen", "blurred", "deleted"]

log = get_logger(__name__)
# Changes of the choice and of the folder, one at a time.
_lock = threading.Lock()


class Refusal(Exception):
    """The change cannot be made. `code` is a key of `wording.BACKDROP_ERRORS`."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Photo:
    name: str
    picture: Picture

    @property
    def path(self) -> Path:
        return self.picture.path

    @property
    def url(self) -> str:
        """The photo itself, sharp; cached for good, like every address with a version."""
        return f"{PHOTOS_URL}/{quote(self.name, safe='')}?v={self.picture.version}"

    @property
    def thumb_url(self) -> str:
        return f"{PHOTOS_URL}/{quote(self.name, safe='')}/thumb?v={self.picture.version}"


@dataclass(frozen=True)
class Backdrop:
    """What stands behind the pages: a photo and its level of blur."""

    photo: Photo
    level: int

    @property
    def version(self) -> str:
        """Changes with the photo, its file and the level."""
        key = f"{self.photo.name}\0{self.photo.picture.version}\0{self.level}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    @property
    def url(self) -> str:
        return f"{URL}?v={self.version}"


@dataclass(frozen=True)
class Choice:
    photo: str | None = None
    """The name of the chosen photo; None: the valley."""
    levels: dict[str, int] = field(default_factory=dict)
    """The level of each photo that was given one. Never changed: a change is a new
    Choice."""

    def level(self, name: str) -> int:
        return self.levels.get(name, DEFAULT_LEVEL)


@dataclass(frozen=True)
class Change:
    """What an action changed, for the event journal."""

    action: Action
    photo: str | None
    """The photo acted on; None when the valley was chosen."""
    blur: int | None
    """That photo's level after the action; None for the valley and a deleted photo."""


# --------------------------------------------------------------------------------------
# The folder
# --------------------------------------------------------------------------------------


def _photo(folder: Path, name: str) -> Photo | None:
    if not name or name.startswith(".") or "/" in name or "\0" in name:
        return None
    found = find_picture(folder / name)
    return Photo(name, found) if found is not None else None


def list_photos(folder: Path) -> list[Photo]:
    """The photos of the folder, by name; none when there is no folder."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    photos = [photo for name in names if (photo := _photo(folder, name)) is not None]
    return sorted(photos, key=lambda photo: (photo.name.casefold(), photo.name))


def find_photo(folder: Path, name: str) -> Photo | None:
    """The photo of the folder called `name`. Only a name the folder lists can be one:
    a path, a hidden file or a file elsewhere is none."""
    try:
        listed = name in os.listdir(folder)
    except OSError:
        return None
    return _photo(folder, name) if listed else None


# --------------------------------------------------------------------------------------
# The choice
# --------------------------------------------------------------------------------------


def read_choice(folder: Path) -> Choice:
    """The choice as the file says, read again only when the file changes."""
    path = folder / CHOICE_FILE
    try:
        info = path.stat()
        return _parse_choice(str(path), info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        return Choice()


@lru_cache(maxsize=8)
def _parse_choice(path: str, inode: int, modified: int, size: int) -> Choice:
    # A file that cannot be read raises, and is not cached; a damaged one is the valley.
    text = Path(path).read_bytes()[:65536]
    try:
        data = json.loads(text)
    except ValueError:
        return Choice()
    if not isinstance(data, dict):
        return Choice()
    photo = data.get("photo")
    levels = data.get("blur", {})
    if not isinstance(photo, str | None) or not isinstance(levels, dict):
        return Choice()
    return Choice(
        photo or None,
        {
            name: level
            for name, level in levels.items()
            if isinstance(name, str) and type(level) is int and 0 <= level <= MAX_LEVEL
        },
    )


def write_choice(folder: Path, choice: Choice) -> None:
    """Write the choice into a new file that then replaces the old one: a reader sees
    either, never a part of one."""
    folder.mkdir(parents=True, exist_ok=True)
    data = {"photo": choice.photo, "blur": dict(sorted(choice.levels.items()))}
    temporary = folder / f"{CHOICE_FILE}.{secrets.token_hex(6)}.tmp"
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
        os.replace(temporary, folder / CHOICE_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def current(folder: Path) -> Backdrop | None:
    """What stands behind the pages; None: the valley."""
    choice = read_choice(folder)
    if choice.photo is None:
        return None
    photo = find_photo(folder, choice.photo)
    return Backdrop(photo, choice.level(photo.name)) if photo is not None else None


# --------------------------------------------------------------------------------------
# Copies made by Pillow
# --------------------------------------------------------------------------------------


def _key(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def _copy_path(folder: Path, photo: Photo, kind: str) -> Path:
    return folder / CACHE_DIR / f"{_key(photo.name)}-{photo.picture.version}-{kind}.webp"


def _make(source: Path, target: Path, box: tuple[int, int], level: int) -> None:
    """Save `source` as a WebP into `target`: turned as its EXIF says, at most `box`,
    blurred by `level`."""
    with Image.open(source) as opened:
        # A JPEG is decoded at a smaller scale where it can be; the box is square, for the
        # photo may yet be turned.
        opened.draft("RGB", (max(box), max(box)))
        if opened.width * opened.height > MAX_PIXELS:
            raise ValueError(f"{opened.width} × {opened.height} pixels is too many")
        profile = opened.info.get("icc_profile") if opened.mode in ("RGB", "RGBA", "P") else None
        image = ImageOps.exif_transpose(opened).convert("RGB")
    image.thumbnail(box, Image.Resampling.LANCZOS)
    if level:
        # As many image pixels as `level` CSS pixels of a 1920 × 1080 window it covers.
        scale = max(WINDOW[0] / image.width, WINDOW[1] / image.height)
        image = image.filter(ImageFilter.GaussianBlur(level / scale))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    try:
        options: dict[str, object] = {"quality": QUALITY}
        if profile:
            options["icc_profile"] = profile
        image.save(temporary, "WEBP", **options)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _prune(folder: Path, photo: Photo, pattern: str, keep: Path | None) -> None:
    """Remove the photo's copies that match `pattern`, except `keep`."""
    for path in (folder / CACHE_DIR).glob(f"{_key(photo.name)}-{pattern}.webp"):
        if path != keep:
            path.unlink(missing_ok=True)


def _copy(folder: Path, photo: Photo, kind: str, box: tuple[int, int], level: int) -> Path | None:
    target = _copy_path(folder, photo, kind)
    if target.is_file():
        return target
    try:
        _make(photo.path, target, box, level)
    except Exception as error:  # a damaged or odd file: the photo itself is shown
        log.warning("could not make a copy of a photo", photo=photo.name, error=str(error))
        return None
    return target


def shown(folder: Path, backdrop: Backdrop) -> tuple[Path, str]:
    """The file behind the pages and its type: at level 0 the photo itself, otherwise its
    blurred copy, made now if it is missing (and the photo's older ones removed)."""
    if backdrop.level == 0:
        return backdrop.photo.path, backdrop.photo.picture.media_type
    box = (LONG_SIDE, LONG_SIDE)
    copy = _copy(folder, backdrop.photo, f"b{backdrop.level}", box, backdrop.level)
    if copy is None:
        return backdrop.photo.path, backdrop.photo.picture.media_type
    _prune(folder, backdrop.photo, "*-b*", copy)
    return copy, WEBP


def thumbnail(folder: Path, photo: Photo) -> tuple[Path, str]:
    """The photo's thumbnail for the gallery and its type, made now if it is missing."""
    copy = _copy(folder, photo, "thumb", THUMB_BOX, 0)
    if copy is None:
        return photo.path, photo.picture.media_type
    _prune(folder, photo, "*-thumb", copy)
    return copy, WEBP


# --------------------------------------------------------------------------------------
# Changes
# --------------------------------------------------------------------------------------


def _free_name(source: Path, directory: Path, stem: str, suffix: str) -> Path:
    """Move `source` into `directory` as `<stem><suffix>`, or `<stem>-2<suffix>` and so on:
    never over a file that is there (a hard link is made only under a free name)."""
    for number in range(1, 10_000):
        target = directory / (f"{stem}{suffix}" if number == 1 else f"{stem}-{number}{suffix}")
        try:
            os.link(source, target, follow_symlinks=False)
        except FileExistsError:
            continue
        source.unlink()
        return target
    raise Refusal("no_name", 409)


def stem(filename: str) -> str:
    """A safe name for an uploaded file, from the name it came with: letters, digits, `_`
    and `-`; never empty, never hidden."""
    base = PurePosixPath(unicodedata.normalize("NFC", filename).replace("\\", "/")).stem
    cleaned = re.sub(r"[^\w-]+", "-", base).strip("-_")[:STEM_LENGTH].strip("-_")
    return cleaned or "photo"


def check(data: bytes) -> str:
    """The type of an uploaded image, or a refusal: an empty or too large file, one that is
    not a PNG, JPEG or WebP, one that Pillow cannot read or that has too many pixels."""
    if not data:
        raise Refusal("empty", 422)
    if len(data) > MAX_BYTES:
        raise Refusal("too_large", 413)
    kind = media_type(data[:12])
    if kind is None:
        raise Refusal("not_image", 415)
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise Refusal("too_many_pixels", 422)
            image.verify()
    except Refusal:
        raise
    except Image.DecompressionBombError:
        raise Refusal("too_many_pixels", 422) from None
    except Exception:
        raise Refusal("damaged", 422) from None
    return kind


def _prepare(folder: Path, backdrop: Backdrop) -> None:
    """Make the copy behind the pages now, so that the next page shows it at once."""
    shown(folder, backdrop)


def add(folder: Path, filename: str, data: bytes) -> Change:
    """Store an uploaded photo under a name of its own and put it behind the pages."""
    kind = check(data)
    with _lock:
        folder.mkdir(parents=True, exist_ok=True)
        temporary = folder / f".upload-{secrets.token_hex(6)}.tmp"
        try:
            temporary.write_bytes(data)
            path = _free_name(temporary, folder, stem(filename), SUFFIXES[kind])
        finally:
            temporary.unlink(missing_ok=True)
        photo = _photo(folder, path.name)
        assert photo is not None
        choice = read_choice(folder)
        levels = {name: level for name, level in choice.levels.items() if name != photo.name}
        write_choice(folder, Choice(photo.name, levels))
        _prepare(folder, Backdrop(photo, DEFAULT_LEVEL))
        thumbnail(folder, photo)
    return Change("uploaded", photo.name, DEFAULT_LEVEL)


def choose(folder: Path, name: str | None) -> Change | None:
    """Put the photo `name` behind the pages, or the valley (None). None: nothing to
    change."""
    with _lock:
        choice = read_choice(folder)
        if name is None:
            if choice.photo is None:
                return None
            write_choice(folder, Choice(None, choice.levels))
            return Change("chosen", None, None)
        photo = find_photo(folder, name)
        if photo is None:
            raise Refusal("missing", 404)
        if choice.photo == photo.name:
            return None
        write_choice(folder, Choice(photo.name, choice.levels))
        level = choice.level(photo.name)
        _prepare(folder, Backdrop(photo, level))
    return Change("chosen", photo.name, level)


def blur(folder: Path, level: int) -> Change | None:
    """Blur the photo behind the pages by `level`. None: it already is."""
    if not 0 <= level <= MAX_LEVEL:
        raise Refusal("bad_level", 422)
    with _lock:
        now = current(folder)
        if now is None:
            raise Refusal("no_photo", 409)
        if now.level == level:
            return None
        choice = read_choice(folder)
        write_choice(folder, Choice(choice.photo, {**choice.levels, now.photo.name: level}))
        _prepare(folder, Backdrop(now.photo, level))
    return Change("blurred", now.photo.name, level)


def delete(folder: Path, name: str) -> Change:
    """Move the photo `name` into `.deleted/`; the valley comes back if it was behind the
    pages."""
    with _lock:
        photo = find_photo(folder, name)
        if photo is None:
            raise Refusal("missing", 404)
        trash = folder / DELETED_DIR
        trash.mkdir(exist_ok=True)
        _free_name(photo.path, trash, Path(name).stem, Path(name).suffix)
        _prune(folder, photo, "*", None)
        choice = read_choice(folder)
        if choice.photo == name or name in choice.levels:
            levels = {other: level for other, level in choice.levels.items() if other != name}
            write_choice(folder, Choice(None if choice.photo == name else choice.photo, levels))
    return Change("deleted", name, None)
