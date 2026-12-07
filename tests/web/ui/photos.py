"""Images for the tests of the photos behind the pages, made by Pillow: never a photo of
the learner's."""

from io import BytesIO

from PIL import Image

ORIENTATION = 0x0112
"""The EXIF tag that says how a photo is to be turned."""


def photo_bytes(
    kind: str = "JPEG", size: tuple[int, int] = (64, 40), *, orientation: int | None = None
) -> bytes:
    """An image of `size` in `kind` (PNG, JPEG or WEBP): a red left half and a blue right
    half, so that which way it is turned can be told; `orientation` goes into its EXIF."""
    image = Image.new("RGB", size, (30, 60, 220))
    image.paste((220, 40, 30), (0, 0, size[0] // 2, size[1]))
    options: dict[str, object] = {}
    if orientation is not None:
        exif = Image.Exif()
        exif[ORIENTATION] = orientation
        options["exif"] = exif
    out = BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()
