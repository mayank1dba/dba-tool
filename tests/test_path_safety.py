"""
Unit tests for app/modules/log_analyzer/path_safety.py.

Pure logic plus real filesystem paths under tmp_path — no Flask app
context, no database, no network. Complements the route-level tests in
tests/test_log_analyzer_push.py, which exercise these same primitives
through the actual /api/push endpoint.
"""

import pytest

from app.modules.log_analyzer.path_safety import (
    PathValidationError, resolve_within_root, validate_date_component,
    validate_path_segment,
)


# ── validate_path_segment ────────────────────────────────────────────────

def test_normal_segment_accepted():
    assert validate_path_segment("mysql-prod-01", "server") == "mysql-prod-01"


def test_segment_with_dots_underscores_accepted():
    assert validate_path_segment("mongo_main.prod-04", "server") == "mongo_main.prod-04"


@pytest.mark.parametrize("bad", [
    "..", ".", "../x", "../../etc", "/tmp/x", "/etc/passwd", "a/b",
    "..\\x", "a\\b", "\\\\server\\share", "", "   ", "-leading-hyphen",
    ".leading-dot", "trailing-dot.", "trailing-hyphen-",
])
def test_unsafe_segments_rejected(bad):
    with pytest.raises(PathValidationError):
        validate_path_segment(bad, "server")


def test_none_segment_rejected():
    with pytest.raises(PathValidationError):
        validate_path_segment(None, "server")


def test_control_character_rejected():
    with pytest.raises(PathValidationError):
        validate_path_segment("server\x00name", "server")


def test_error_message_is_generic_and_names_the_field():
    try:
        validate_path_segment("../x", "server")
    except PathValidationError as exc:
        assert "server" in str(exc)
        assert "../x" not in str(exc)  # never echo the rejected value


# ── validate_date_component ──────────────────────────────────────────────

def test_valid_date_accepted():
    assert validate_date_component("2026-01-01") == "2026-01-01"


@pytest.mark.parametrize("bad", [
    "../../etc", "2026-99-99", "2026-1-1", "2026-02-30", "",
    "   ", "2026/01/01", "not-a-date", "2026-01-01x", "2026-01-01T00:00",
])
def test_invalid_dates_rejected(bad):
    with pytest.raises(PathValidationError):
        validate_date_component(bad)


def test_none_date_rejected():
    with pytest.raises(PathValidationError):
        validate_date_component(None)


# ── resolve_within_root ──────────────────────────────────────────────────

def test_contained_path_resolves(tmp_path):
    result = resolve_within_root(tmp_path, "server-a", "2026-01-01.gz")
    assert result == (tmp_path / "server-a" / "2026-01-01.gz").resolve()


def test_traversal_component_rejected_even_if_pre_validated_elsewhere(tmp_path):
    # resolve_within_root is the second, independent layer: it must catch
    # an escape attempt even if a caller forgot (or a future bug skipped)
    # the component-level validation above.
    with pytest.raises(PathValidationError):
        resolve_within_root(tmp_path, "..", "outside.txt")


def test_absolute_component_rejected(tmp_path):
    with pytest.raises(PathValidationError):
        resolve_within_root(tmp_path, "/etc/passwd")


def test_sibling_directory_sharing_string_prefix_is_not_fooled(tmp_path):
    # A naive `str(x).startswith(str(root))` check would be fooled by a
    # sibling directory whose name happens to start with the root's name.
    root = tmp_path / "logs"
    root.mkdir()
    sibling = tmp_path / "logs-evil"
    sibling.mkdir()
    with pytest.raises(PathValidationError):
        resolve_within_root(root, "..", "logs-evil", "x.txt")
