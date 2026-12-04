"""The clern sandbox supervisor: runs inside the container as PID 1.

Reads one `Job` as JSON from stdin, analyses / compiles / runs it, and prints exactly
one `Report` as JSON on stdout. The wire format is defined by
`src/clern/sandbox/models.py` in the main repository; this package is stdlib-only
and does not import it, so every field name and default here mirrors that file.
"""
