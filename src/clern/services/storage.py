"""Making machine-produced text storable in PostgreSQL.

PostgreSQL rejects NUL in `text` and inside JSONB strings, and an unpaired surrogate cannot
be encoded as UTF-8 at all. Compiler output, sanitizer reports, checker fragments and error
messages are produced by programs and may contain either, so they are cleaned before they
are stored: NUL becomes U+FFFD and unencodable characters become `?`. User input is never
cleaned: it is rejected instead (`clern.content.spec.unstorable_reason`), so that what is
judged is exactly what the user sent.
"""

from typing import Any

REPLACEMENT = "�"


def storable_text(text: str) -> str:
    """`text` with NUL replaced and unencodable characters substituted."""
    cleaned = text.replace("\x00", REPLACEMENT)
    try:
        cleaned.encode("utf-8")
    except UnicodeEncodeError:
        cleaned = cleaned.encode("utf-8", errors="replace").decode("utf-8")
    return cleaned


def storable_json(value: Any) -> Any:
    """A copy of a JSON-like value with every string (keys included) made storable."""
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, dict):
        return {
            storable_text(key) if isinstance(key, str) else key: storable_json(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [storable_json(item) for item in value]
    return value


def clip(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, marked when cut."""
    return text if len(text) <= limit else text[:limit] + " [...]"
