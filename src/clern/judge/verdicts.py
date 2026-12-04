"""Verdicts of a judged submission."""

from enum import StrEnum


class Verdict(StrEnum):
    """Outcome of judging one submission (or one test of it).

    The value is the short code shown to the user and stored in the database.
    """

    OK = "OK"
    """Accepted: every test passed and no rule was broken."""

    WA = "WA"
    """Wrong answer: the output differs from the expected one."""

    PE = "PE"
    """Presentation error: the tokens are right, only whitespace or layout differs."""

    CE = "CE"
    """Compile error: the source did not compile (or could not be analysed)."""

    RE = "RE"
    """Runtime error: non-zero exit code or killed by a signal."""

    TL = "TL"
    """Time limit exceeded (CPU or wall-clock)."""

    ML = "ML"
    """Memory limit exceeded."""

    OL = "OL"
    """Output limit exceeded: the program printed too much."""

    RV = "RV"
    """Rule violation: the source breaks a restriction of the task (`forbid`, `require`, ...)."""

    SAN = "SAN"
    """Sanitizer finding: memory error or undefined behaviour detected at run time."""

    IE = "IE"
    """Internal error: the platform failed, not the submission."""
