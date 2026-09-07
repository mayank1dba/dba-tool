"""
path_safety — shared validation for request-controlled path components used
to build filesystem paths under LOG_STORE_PATH.

The /log-analyzer/api/push endpoint is a machine-to-machine ingestion point
(no ToolUser login — see routes.py) that takes a `server` label and a `date`
directly from an untrusted POST body and uses them to build a destination
directory/filename under the trusted log storage root. Because the value
is never checked against the inventory database, a caller who has the
shared push token can submit any string. This module rejects anything that
isn't a plain, single path segment (or, for dates, a canonical calendar
date) rather than trying to "clean up" a malicious value into a safe one —
a value that fails validation is an error, never silently rewritten.

Component validation alone is treated as the first layer, not the only
one: resolve_within_root() is a second, independent containment check that
must also pass, so a bug in the allow-list regex (or a future change to
it) can't by itself turn into a path-traversal write.
"""

import re
from datetime import datetime
from pathlib import Path

# One path segment: letters/digits/._- only, must start and end with an
# alphanumeric character (blocks a leading/trailing "." or "-", and
# therefore also blocks the literal values "." and ".." outright, since
# neither starts with an alphanumeric character). No "/" or "\" can ever
# appear in this character class, so this alone rules out both traversal
# and absolute paths. Length is capped generously below the filesystem
# limit most platforms enforce (255) to leave room for the "<date>.<ext>"
# filename appended alongside it.
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,118}[A-Za-z0-9])?$")

_DATE_FORMAT = "%Y-%m-%d"


class PathValidationError(ValueError):
    """Raised when a request-controlled path component fails validation.

    The message is always safe to return to the caller as-is — generic,
    never includes the offending value or any resolved filesystem path.
    """


def validate_path_segment(value: str, field_name: str = "value") -> str:
    """
    Validate that `value` is a single, safe path segment: no "..", ".",
    path separators ("/" or "\\"), absolute-path markers, NUL/control
    characters, or empty content. Returns the trimmed value unchanged on
    success. Raises PathValidationError (never silently sanitizes) on
    any failure.
    """
    if value is None:
        raise PathValidationError(f"{field_name} is required.")
    value = value.strip()
    if not value:
        raise PathValidationError(f"{field_name} is required.")
    if any(ord(ch) < 0x20 for ch in value):
        raise PathValidationError(f"{field_name} contains control characters.")
    if not _SEGMENT_RE.match(value):
        raise PathValidationError(
            f"{field_name} is invalid — use only letters, digits, '.', '_', "
            f"'-', with no path separators."
        )
    return value


def validate_date_component(value: str) -> str:
    """
    Validate that `value` is a real calendar date in canonical YYYY-MM-DD
    form. Both malformed input (wrong shape, out-of-range month/day) and
    non-canonical-but-parseable input (e.g. "2026-1-1") are rejected —
    the round trip through strftime must reproduce the exact input.
    """
    if value is None:
        raise PathValidationError("date is required.")
    value = value.strip()
    if not value:
        raise PathValidationError("date is required.")
    try:
        parsed = datetime.strptime(value, _DATE_FORMAT)
    except ValueError:
        raise PathValidationError("date must be a valid calendar date in YYYY-MM-DD format.")
    if parsed.strftime(_DATE_FORMAT) != value:
        raise PathValidationError("date must be in canonical YYYY-MM-DD format.")
    return value


def resolve_within_root(root: Path, *parts: str) -> Path:
    """
    Join `parts` onto `root` and verify the fully resolved result is
    actually contained within `root`. This is a real path-resolution
    containment check (Path.resolve() + Path.is_relative_to()), not a
    string prefix comparison — a `str(x).startswith(str(root))` check
    can be fooled by a sibling path sharing the same string prefix (e.g.
    "/data/logs-evil" starts with the string "/data/logs" but is not
    inside it).

    Raises PathValidationError if the result would escape `root`.
    """
    root_resolved = root.resolve()
    candidate = root_resolved.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise PathValidationError("Resulting path escapes the trusted storage root.")
    return candidate
