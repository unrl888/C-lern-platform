"""Pictures of one's own: the learner's picture on the cover of the profile
(`CLERN_PICTURE`, served at URL) and a photo behind the pages instead of the valley
(`CLERN_BACKDROP`, served at BACKDROP_URL). Without a picture the cover shows what is
behind the pages: the photo, or else the valley.

Each file stays where it lies: it is served from there, never copied into the
repository, so a photo whose rights belong to someone else is not published with the
code (keep it, for instance, in the git-ignored `local/`). Only PNG, JPEG and WebP files
of at most MAX_BYTES are shown; anything else counts as no picture.
"""

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MAX_BYTES: Final = 16 * 1024 * 1024
URL: Final = "/picture"
BACKDROP_URL: Final = "/backdrop"


@dataclass(frozen=True)
class Picture:
    path: Path
    media_type: str
    version: str
    """Changes whenever the file does. It goes into the address, which can then be cached
    for good: a new picture comes under a new address."""
    route: str = URL

    @property
    def url(self) -> str:
        return f"{self.route}?v={self.version}"


def media_type(head: bytes) -> str | None:
    """The type of an image by its first bytes (at least 12): PNG, JPEG or WebP."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def find_picture(path: Path | None, route: str = URL) -> Picture | None:
    """The picture at `path`, served at `route`, or None: no path, no such file, too big,
    not an image."""
    if path is None:
        return None
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
            return None
        with path.open("rb") as file:
            kind = media_type(file.read(12))
    except OSError:
        return None
    if kind is None:
        return None
    return Picture(path, kind, f"{info.st_mtime_ns:x}{info.st_size:x}", route)
