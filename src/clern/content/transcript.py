"""Plain text from lecture subtitles, for the author of a lesson to read.

`python -m clern.content transcript FILE... [-o OUT]` is the command line.

Subtitle files (`.srt`, `.vtt`) and plain transcripts (`.txt`) become clean text: no
cue numbers, timestamps, positioning or inline tags, no WebVTT header and no `NOTE`,
`STYLE` or `REGION` blocks, no `[music]`-style annotations, and without the rolling
repetition of automatic captions, where each cue repeats the previous line and adds a
few words. The text is grouped into paragraphs, one per minute of the lecture, each
starting with the time of its first cue (`[12:30]`, or `[1:02:05]` after an hour), so
that notes can refer to a place in the lecture.

A `.txt` file may carry times itself: a line that is only a time (`0:00`, `[12:30]`) or
starts with one (`[12:30] text`) is read as a time mark, so the output of this module
reads back to the same text. Without any time mark, the paragraphs of a `.txt` file are
kept as they are.

Repetition is removed from the cues of `.srt` and `.vtt` files, line by line: a line
equal to one of the two previous lines is dropped, and when a line starts where the
previous one ends (all of the previous line, or at least `MIN_OVERLAP` words of it), only
the new words are kept. A `.txt` file has no cues, its line breaks are only wrapping, and
a phrase said twice is kept.

Standard library only.
"""

import html
import re
import textwrap
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

type Kind = Literal["srt", "vtt", "txt"]

KINDS: Final[dict[str, Kind]] = {".srt": "srt", ".vtt": "vtt", ".txt": "txt"}
"""File suffix (lowercase) -> format."""

MIN_OVERLAP: Final = 3
"""Words a line must share with the end of the previous line to count as a repetition,
unless it repeats all of it."""
MARK_EVERY_S: Final = 60
"""A paragraph, with a time mark, starts at the first cue of every such interval."""
WIDTH: Final = 100
"""Paragraphs are wrapped to this many characters."""

_TIME = r"(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?"
_TIMING_RE = re.compile(rf"{_TIME}[ \t]*-->[ \t]*{_TIME}")
"""A cue timing line, `00:01:02,500 --> 00:01:05,000` (settings may follow)."""
_TEXT_TIME_RE = re.compile(r"\[?(?:(\d+):)?(\d{1,2}):(\d{2})\]?(?:[ \t]+(.*))?")
"""A time mark in a plain transcript: alone on its line, or before the text."""
_VTT_BLOCK_RE = re.compile(r"(?:NOTE|STYLE|REGION)(?:[ \t].*)?")
_VTT_TAG_RE = re.compile(r"<[^>]*>")
"""Every WebVTT tag: `<c.yellow>`, `<v Speaker>`, `<00:01:02.500>`, `</i>`, ..."""
_SRT_TAG_RE = re.compile(r"</?(?:[bisu]|font)\b[^>]*>", re.IGNORECASE)
"""The HTML-like tags SRT files use; a lone `<` (as in `a < b`) is text."""
_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
"""Override tags such as `{\\an8}` that some SRT files carry."""
_ANNOTATION_RE = re.compile(r"\[[^\]]*\]|[♪♫]+")
"""A whole line that only describes a sound: `[музыка]`, `[Applause]`, `♪`."""
_INVISIBLE: Final = dict.fromkeys(map(ord, "​‎‏﻿"))


class TranscriptError(Exception):
    """A file that cannot be turned into a transcript; the message names the file."""


@dataclass
class Cue:
    start: float | None
    """Seconds from the start of the file; None in a plain transcript without times."""
    lines: list[str] = field(default_factory=list)
    """The text as written, one entry per line."""
    paragraph: bool = False
    """The cue starts a paragraph of its own (a plain transcript without times)."""


# --------------------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------------------


def file_kind(path: Path) -> Kind:
    """The format of `path`, by its suffix."""
    kind = KINDS.get(path.suffix.lower())
    if kind is None:
        expected = ", ".join(KINDS)
        raise TranscriptError(
            f"{path}: unsupported file type {path.suffix or '(none)'!r}; expected {expected}"
        )
    return kind


def read_text(path: Path) -> str:
    """The text of `path`: UTF-8 (or UTF-16 with a byte order mark), line ends unified."""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise TranscriptError(f"{path}: cannot read: {error.strerror}") from None
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16")
        else:
            text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise TranscriptError(
            f"{path}: not valid UTF-8 (byte {error.start}); convert it first,"
            " e.g. iconv -f cp1251 -t utf-8"
        ) from None
    return text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")


def _seconds(hours: str | None, minutes: str, seconds: str, fraction: str | None) -> float:
    total = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    if fraction:
        total += int(fraction) / 10 ** len(fraction)
    return float(total)


def parse_cues(text: str, kind: Kind) -> list[Cue]:
    """The cues of a file's text, lines as written (tags are removed later)."""
    lines = text.split("\n")
    if kind == "txt":
        return _plain_cues(lines)
    return _timed_cues(lines, vtt=kind == "vtt")


def _timed_cues(lines: list[str], *, vtt: bool) -> list[Cue]:
    cues: list[Cue] = []
    current: Cue | None = None
    index = 0
    if vtt and lines and lines[0].strip().startswith("WEBVTT"):
        # The header: WEBVTT and metadata such as `Kind:` up to the first blank line.
        while index < len(lines) and lines[index].strip():
            index += 1
    after_blank = True
    while index < len(lines):
        stripped = lines[index].strip()
        timing = _TIMING_RE.match(stripped)
        followed_by_timing = index + 1 < len(lines) and bool(
            _TIMING_RE.match(lines[index + 1].strip())
        )
        if timing is not None:
            current = Cue(start=_seconds(timing[1], timing[2], timing[3], timing[4]))
            cues.append(current)
        elif not stripped:
            pass
        elif vtt and after_blank and _VTT_BLOCK_RE.fullmatch(stripped):
            while index < len(lines) and lines[index].strip():
                index += 1
            continue
        elif followed_by_timing and (stripped.isdigit() or (vtt and after_blank)):
            pass  # a cue number (SRT) or a cue identifier (WebVTT)
        elif current is not None:
            current.lines.append(stripped)
        after_blank = not stripped
        index += 1
    return cues


def _plain_cues(lines: list[str]) -> list[Cue]:
    marks = [_TEXT_TIME_RE.fullmatch(line.strip()) for line in lines]
    cues: list[Cue] = []
    if any(marks):
        current = Cue(start=None)
        cues.append(current)
        for line, mark in zip(lines, marks, strict=True):
            if mark is not None:
                current = Cue(start=_seconds(mark[1], mark[2], mark[3], None))
                cues.append(current)
                if mark[4]:
                    current.lines.append(mark[4])
            elif line.strip():
                current.lines.append(line.strip())
        return cues
    paragraph: Cue | None = None
    for line in lines:
        if not line.strip():
            paragraph = None
        else:
            if paragraph is None:
                paragraph = Cue(start=None, paragraph=True)
                cues.append(paragraph)
            paragraph.lines.append(line.strip())
    return cues


# --------------------------------------------------------------------------------------
# Cleaning and joining
# --------------------------------------------------------------------------------------


def clean_line(line: str, kind: Kind) -> str:
    """The words of one line of text: tags, entities and annotations removed."""
    if kind == "vtt":
        line = html.unescape(_VTT_TAG_RE.sub("", line))
    elif kind == "srt":
        line = html.unescape(_ASS_TAG_RE.sub("", _SRT_TAG_RE.sub("", line)))
    line = " ".join(line.translate(_INVISIBLE).split())
    if _ANNOTATION_RE.fullmatch(line):
        return ""
    return line


def _overlap(previous: Sequence[str], words: Sequence[str]) -> int:
    """The length of the longest end of `previous` that `words` start with."""
    for length in range(min(len(previous), len(words)), 0, -1):
        if list(previous[-length:]) == list(words[:length]):
            return length
    return 0


def _new_words(words: list[str], recent: Sequence[list[str]]) -> list[str]:
    """What `words` add to the recent lines (the last one last)."""
    if any(words == line for line in recent):
        return []
    if recent:
        previous = recent[-1]
        length = _overlap(previous, words)
        if length == len(previous) or length >= MIN_OVERLAP:
            return words[length:]
    return words


def clock(seconds: float) -> str:
    """`[mm:ss]`, or `[h:mm:ss]` from an hour on."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"[{hours}:{minutes:02}:{secs:02}]"
    return f"[{minutes:02}:{secs:02}]"


def render(cues: Iterable[Cue], kind: Kind) -> str:
    """The cues as paragraphs of clean text (see the module docstring); empty if none."""
    paragraphs: list[tuple[float | None, list[str]]] = []
    recent: list[list[str]] = []
    interval = -1
    for cue in cues:
        first = True
        for line in cue.lines:
            words = clean_line(line, kind).split()
            if not words:
                continue
            new = words if kind == "txt" else _new_words(words, recent)
            recent = [*recent[-1:], words]
            if not new:
                continue
            if cue.start is not None and int(cue.start // MARK_EVERY_S) > interval:
                interval = int(cue.start // MARK_EVERY_S)
                paragraphs.append((cue.start, []))
            elif not paragraphs or (cue.paragraph and first):
                paragraphs.append((None, []))
            paragraphs[-1][1].extend(new)
            first = False
    return "".join(_paragraph(start, words) for start, words in paragraphs)


def _paragraph(start: float | None, words: list[str]) -> str:
    text = " ".join(words)
    if start is not None:
        text = f"{clock(start)} {text}"
    wrapped = textwrap.fill(text, width=WIDTH, break_long_words=False, break_on_hyphens=False)
    return wrapped + "\n\n"


def transcript(paths: Sequence[Path]) -> str:
    """The transcript of `paths` in the given order; with several files, each starts with
    a `=== name ===` line. Raises `TranscriptError` for the first file that fails."""
    parts: list[str] = []
    for path in paths:
        kind = file_kind(path)
        text = render(parse_cues(read_text(path), kind), kind)
        if not text:
            raise TranscriptError(f"{path}: no text found; is it really a {kind} file?")
        parts.append(f"=== {path.name} ===\n\n{text}" if len(paths) > 1 else text)
    return "".join(parts).rstrip("\n") + "\n"
