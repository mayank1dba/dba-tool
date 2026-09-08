"""
Unit tests for the new validators in app/modules/slow_log/ssh_service.py
(Security Change Set 05). Pure logic — no paramiko, no Flask app context,
no network.
"""

import pytest

from app.modules.slow_log.ssh_service import (
    SSHError, validate_db_type, validate_remote_path, validate_ssh_target,
)


# ── validate_db_type — strict allow-list ─────────────────────────────────

@pytest.mark.parametrize("db_type", ["mysql", "mariadb", "mongodb"])
def test_supported_db_type_accepted(db_type):
    assert validate_db_type(db_type) == db_type


@pytest.mark.parametrize("bad", [
    "postgresql", "oracle", "", "MySQL", "mysql; rm -rf /",
    "mysql && cat /etc/passwd", "../../etc",
])
def test_unsupported_or_malicious_db_type_rejected(bad):
    with pytest.raises(SSHError):
        validate_db_type(bad)


# ── validate_remote_path ─────────────────────────────────────────────────

def test_legitimate_absolute_path_accepted():
    path = "/var/log/mysql/mysql-slow.log"
    assert validate_remote_path(path) == path


def test_path_with_shell_metacharacters_still_accepted_by_shape_check():
    # This function is a SHAPE check, not the injection defense — a path
    # containing shell metacharacters is not itself rejected here (a
    # legitimate path could, in principle, contain almost any printable
    # character); the actual defense is that every embedding site quotes
    # the value with shlex.quote() before it reaches a shell — see
    # test_slow_log_ssh_safety.py for proof that neutralization, not this
    # function, is what stops the metacharacters from taking effect.
    path = "/var/log/x; rm -rf /"
    assert validate_remote_path(path) == path


@pytest.mark.parametrize("bad", ["", "   ", None, "relative/path.log", "not-a-path"])
def test_empty_or_relative_path_rejected(bad):
    with pytest.raises(SSHError):
        validate_remote_path(bad)


def test_path_with_null_byte_rejected():
    with pytest.raises(SSHError):
        validate_remote_path("/var/log/x\x00.log")


def test_path_with_newline_rejected():
    with pytest.raises(SSHError):
        validate_remote_path("/var/log/x\nrm -rf /")


def test_path_with_carriage_return_rejected():
    with pytest.raises(SSHError):
        validate_remote_path("/var/log/x\r.log")


def test_overlong_path_rejected():
    with pytest.raises(SSHError):
        validate_remote_path("/" + "a" * 5000)


def test_error_message_names_the_field_not_the_value():
    try:
        validate_remote_path("relative.log", field_name="log_file")
    except SSHError as exc:
        assert "log_file" in str(exc)


# ── validate_ssh_target ───────────────────────────────────────────────────

def test_valid_host_port_accepted():
    host, port = validate_ssh_target("10.0.0.5", 22)
    assert host == "10.0.0.5"
    assert port == 22


def test_rfc1918_and_hostname_remain_allowed():
    # Explicitly not blocked — see the function's own docstring. This is
    # a shape check only; RBAC (tested in test_slow_log_ssh_safety.py) is
    # the real control on who can reach this at all.
    for host in ("192.168.1.10", "10.0.0.1", "mysql-prod-01.internal", "::1"):
        validate_ssh_target(host, 22)  # must not raise


def test_empty_host_rejected():
    with pytest.raises(SSHError):
        validate_ssh_target("", 22)


def test_host_with_control_characters_rejected():
    with pytest.raises(SSHError):
        validate_ssh_target("10.0.0.5\n; rm -rf /", 22)


def test_host_with_space_rejected():
    with pytest.raises(SSHError):
        validate_ssh_target("10.0.0.5 extra", 22)


@pytest.mark.parametrize("bad_port", [0, -1, 65536, 999999, "not-a-port", None])
def test_malformed_or_out_of_range_port_rejected(bad_port):
    with pytest.raises(SSHError):
        validate_ssh_target("10.0.0.5", bad_port)


def test_port_boundaries_accepted():
    validate_ssh_target("10.0.0.5", 1)
    validate_ssh_target("10.0.0.5", 65535)
