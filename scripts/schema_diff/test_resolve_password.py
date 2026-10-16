"""
Tests for resolve_password() in extract_mysql.py and extract_mongo.py —
security hardening so a missing/unreadable/directory/empty password_file
produces one clear, sanitized PasswordFileError instead of a raw OSError
subtype (whose default message, while not containing the actual
credential, could still be an unhelpful/inconsistent way to surface a
misconfiguration to whoever runs these scripts).

These are standalone scripts (no Flask/app import, no package __init__.py
anywhere under scripts/schema_diff/ — see each script's own module
docstring for why), so they're imported here by file path rather than as
installed/importable packages.
"""
import importlib.util
import os
import stat
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))


def _import_script(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


extract_mysql = _import_script("extract_mysql")
extract_mongo = _import_script("extract_mongo")

MODULES = [extract_mysql, extract_mongo]


def _running_as_root():
    # root can read/write past normal permission bits, so the
    # "unreadable file" test is only meaningful for a non-root user --
    # this environment's own test runs may be root, so skip gracefully
    # rather than report a false failure.
    return hasattr(os, "geteuid") and os.geteuid() == 0


# ── Valid configurations (prior behavior preserved exactly) ────────────

@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_valid_password_file_returns_stripped_content(tmp_path, module):
    pw_file = tmp_path / "pw.txt"
    pw_file.write_text("  s3cr3t-value  \n")
    result = module.resolve_password({"password_file": str(pw_file)})
    assert result == "s3cr3t-value"


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_inline_password_used_when_no_password_file(module):
    assert module.resolve_password({"password": "inline-value"}) == "inline-value"


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_password_file_takes_precedence_over_inline_password(tmp_path, module):
    pw_file = tmp_path / "pw.txt"
    pw_file.write_text("from-file")
    result = module.resolve_password({"password_file": str(pw_file), "password": "from-inline"})
    assert result == "from-file"


def test_mysql_no_password_at_all_returns_empty_string():
    # mysql's own connect() passes this straight to pymysql, which expects
    # a string, never None -- preserved exactly as before.
    assert extract_mysql.resolve_password({}) == ""


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_matches_the_real_scrubbed_config_shape(module):
    """The two real schema-diff config files currently on disk have
    password_file: null and password: "" (scrubbed, not absent) -- confirm
    that exact shape still resolves cleanly to an empty/falsy password,
    with no exception, for both engines."""
    connection = {"host": "x", "port": 1, "user": "ttlread", "password": "", "password_file": None}
    assert not module.resolve_password(connection)


def test_mongo_no_password_at_all_returns_none():
    # mongo's own connect() does `resolve_password(connection) or None` to
    # support anonymous/no-auth connections -- resolve_password() itself
    # must keep returning None (not "") here, or that call site's behavior
    # would silently change.
    assert extract_mongo.resolve_password({}) is None


# ── Hardened error paths ─────────────────────────────────────────────

@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_missing_password_file_raises_clear_error(tmp_path, module):
    missing = tmp_path / "does-not-exist.txt"
    with pytest.raises(module.PasswordFileError) as excinfo:
        module.resolve_password({"password_file": str(missing)})
    assert "not found" in str(excinfo.value)
    assert str(missing) in str(excinfo.value)


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_directory_as_password_file_raises_clear_error(tmp_path, module):
    with pytest.raises(module.PasswordFileError) as excinfo:
        module.resolve_password({"password_file": str(tmp_path)})
    assert "directory" in str(excinfo.value)


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_empty_password_file_raises_clear_error(tmp_path, module):
    pw_file = tmp_path / "empty.txt"
    pw_file.write_text("")
    with pytest.raises(module.PasswordFileError) as excinfo:
        module.resolve_password({"password_file": str(pw_file)})
    assert "empty" in str(excinfo.value)


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_whitespace_only_password_file_treated_as_empty(tmp_path, module):
    pw_file = tmp_path / "whitespace.txt"
    pw_file.write_text("   \n\t  ")
    with pytest.raises(module.PasswordFileError) as excinfo:
        module.resolve_password({"password_file": str(pw_file)})
    assert "empty" in str(excinfo.value)


@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits only")
def test_unreadable_password_file_raises_clear_error(tmp_path, module):
    if _running_as_root():
        pytest.skip("permission bits don't block root from reading a file")
    pw_file = tmp_path / "secret.txt"
    pw_file.write_text("some-password")
    os.chmod(pw_file, 0)
    try:
        with pytest.raises(module.PasswordFileError) as excinfo:
            module.resolve_password({"password_file": str(pw_file)})
        assert "not readable" in str(excinfo.value) or "permission" in str(excinfo.value).lower()
    finally:
        os.chmod(pw_file, stat.S_IRUSR | stat.S_IWUSR)


# ── Never expose credential content in the error message itself ───────

@pytest.mark.parametrize("module", MODULES, ids=["mysql", "mongo"])
def test_error_messages_never_contain_a_real_password_value(tmp_path, module):
    """Defense-in-depth: even for the one error case that happens AFTER a
    file was successfully opened (empty-content), the exception message
    must never be built from the file's own content -- only from the path
    and a fixed, generic description of the problem."""
    pw_file = tmp_path / "empty.txt"
    pw_file.write_text("")
    with pytest.raises(module.PasswordFileError) as excinfo:
        module.resolve_password({"password_file": str(pw_file)})
    # The only possibly-sensitive-looking substring in the message is the
    # file PATH itself (by design, for diagnosability) -- confirm the
    # message is exactly the path plus a fixed, known-safe phrase, nothing
    # else that could have come from file content.
    message = str(excinfo.value)
    assert message == f"password_file is empty: {pw_file}"
