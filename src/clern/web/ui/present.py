"""Small formatting helpers for the pages: numbers, sizes, durations, dates, plurals, and
where two outputs differ. Text they return is plain; templates escape it."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Final

from clern.judge.checkers import MismatchUnit
from clern.services.views import Item

NBSP: Final = " "
LINES_SHOWN: Final = 10
"""Line numbers listed in one sentence before "…"."""

_TOKEN = re.compile(r"[^ \t\n\r\f\v]+")


def by_id(items: Sequence[Item]) -> dict[int, Item]:
    """Items by the id an answer names them with: their order on screen is shuffled."""
    return {item.id: item for item in items}


def plural(number: int, one: str, few: str, many: str) -> str:
    """The Russian plural form for `number`: 1 задача, 2 задачи, 5 задач."""
    number = abs(number)
    if number % 10 == 1 and number % 100 != 11:
        return one
    if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        return few
    return many


def integer(number: int) -> str:
    """Thousands separated by non-breaking spaces: 1 234 567."""
    return f"{number:,}".replace(",", NBSP)


def count(number: int, one: str, few: str, many: str) -> str:
    return f"{integer(number)}{NBSP}{plural(number, one, few, many)}"


def decimal(value: float, digits: int = 1) -> str:
    """A number with a decimal comma and no trailing zeros: 1,5; 2; 0,25."""
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def duration(ms: float | None) -> str:
    if ms is None:
        return "—"
    if ms < 1:
        return f"<{NBSP}1{NBSP}мс"
    if ms < 10:
        return f"{decimal(ms)}{NBSP}мс"
    if ms < 1000:
        return f"{round(ms)}{NBSP}мс"
    return f"{decimal(ms / 1000, 2)}{NBSP}с"


def memory(kb: int | None) -> str:
    if kb is None:
        return "—"
    if kb < 1024:
        return f"{kb}{NBSP}КБ"
    return f"{decimal(kb / 1024)}{NBSP}МБ"


def size(data_bytes: int) -> str:
    if data_bytes < 1024:
        return f"{data_bytes}{NBSP}{plural(data_bytes, 'байт', 'байта', 'байт')}"
    if data_bytes < 1024 * 1024:
        return f"{decimal(data_bytes / 1024)}{NBSP}КБ"
    return f"{decimal(data_bytes / 1024 / 1024)}{NBSP}МБ"


def instructions(number: int | None) -> str:
    return "—" if number is None else integer(number)


def lines_text(lines: Sequence[int]) -> str:
    """`строка 5`, `строки 5, 9`, `строки 1, 2, … (всего 30)`."""
    unique = sorted(set(lines))
    if not unique:
        return ""
    shown = ", ".join(str(line) for line in unique[:LINES_SHOWN])
    if len(unique) > LINES_SHOWN:
        shown += f", … (всего {len(unique)})"
    return f"{'строка' if len(unique) == 1 else 'строки'} {shown}"


MONTHS: Final = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


MONTHS_SHORT: Final = (
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


WEEKDAYS_LONG: Final = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


def timestamp(moment: datetime) -> str:
    """A server-side rendering in UTC; the page script shows it in the user's time zone."""
    utc = moment.astimezone(UTC)
    return f"{utc.day} {MONTHS[utc.month - 1]} {utc.year}, {utc:%H:%M} UTC"


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def day(value: date, today: date | None = None) -> str:
    """A study day: `6 декабря`, with the year when it is not the year of `today`."""
    text = f"{value.day}{NBSP}{MONTHS[value.month - 1]}"
    if today is None or value.year != today.year:
        text += f" {value.year}"
    return text


def weekday(value: date) -> str:
    """`Воскресенье, 6 декабря`: a day with its name, for a page's heading."""
    return f"{WEEKDAYS_LONG[value.weekday()].capitalize()}, {day(value, value)}"


def short_day(value: date) -> str:
    """`6.12`: for tight places such as chart labels."""
    return f"{value.day}.{value.month:02}"


def percent(part: int, whole: int) -> str:
    """`75 %`, `—` when there is nothing to divide."""
    if whole <= 0:
        return "—"
    return f"{round(part * 100 / whole)}{NBSP}%"


def ratio(mine: float, reference: float) -> str | None:
    """How `mine` compares with `reference`: `в 1,5 раза больше`, `столько же`."""
    if mine <= 0 or reference <= 0:
        return None
    factor = mine / reference
    if 0.95 <= factor <= 1.05:
        return "примерно столько же, сколько"
    if factor > 1:
        return f"в {decimal(factor)} {plural_times(factor)} больше, чем"
    return f"в {decimal(1 / factor)} {plural_times(1 / factor)} меньше, чем"


def plural_times(factor: float) -> str:
    rounded = round(factor, 1)
    if rounded != int(rounded):
        return "раза"
    return plural(int(rounded), "раз", "раза", "раз")


# --------------------------------------------------------------------------------------
# Outputs
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OutputLine:
    number: int
    text: str
    marked: bool


def output_lines(text: str, marked: int | None = None) -> list[OutputLine]:
    """`text` split into lines for display; line `marked` (1-based) is highlighted."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [
        OutputLine(number, line.removesuffix("\r"), number == marked)
        for number, line in enumerate(lines, 1)
    ]


def mismatch_line(text: str | None, unit: MismatchUnit, index: int) -> int | None:
    """The line of `text` holding the `index`-th (1-based) byte, line or token."""
    if text is None:
        return None
    match unit:
        case MismatchUnit.LINE:
            return index
        case MismatchUnit.BYTE:
            prefix = text.encode()[: max(0, index - 1)].decode(errors="replace")
            return prefix.count("\n") + 1
        case MismatchUnit.TOKEN:
            for number, found in enumerate(_TOKEN.finditer(text), 1):
                if number == index:
                    return text.count("\n", 0, found.start()) + 1
            return None


def visible_whitespace(fragment: str) -> str:
    """Spaces, tabs and line ends made visible, for layout differences."""
    return fragment.replace(" ", "·").replace("\t", "→").replace("\r", "␍").replace("\n", "↵")
