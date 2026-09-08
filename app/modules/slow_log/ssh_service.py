"""
SSH Service for the Slow Log module.

Handles all remote operations via Paramiko (SSH + SFTP):
  - Test connectivity
  - Execute commands (grep, awk, python3 filter scripts)
  - Get file metadata (size, modification time, free disk)
  - SFTP copy from server to Docker container

Design decisions:
  - Password-only auth (per requirements, no key file support needed)
  - No SSH credentials are stored anywhere - passed in per request
  - Every connection is opened and closed within one request
  - Tight timeouts: connect=10s, command timeout configurable per call
  - AutoAddPolicy for host keys - this is an internal tool connecting to
    servers the DBA owns, not arbitrary internet hosts
"""

import logging
import os
import shlex
import stat

import paramiko

logger = logging.getLogger(__name__)


class SSHError(Exception):
    """Raised on SSH connection or command failure — also raised, deliberately,
    for input-validation failures below, so the existing per-route
    `except SSHError` handlers (which already return the app's established
    `{"ok": False, "message": ...}` convention, no new response shape) catch
    both without any route-level changes.
    """


# ── input validation ───────────────────────────────────────────────────────
#
# Every value validated here is untrusted (per-request SSH credentials and
# a free-text remote path — see routes.py's module docstring: "SSH
# credentials are passed in each request... the user fills them in Step 1").
# Validation is the FIRST layer, never the only one: every command string
# built anywhere in this module still passes each interpolated argument
# through shlex.quote() as well (see exec_command call sites below) — do
# not remove the quoting because a value already "looks" validated.

_ALLOWED_DB_TYPES = ("mysql", "mariadb", "mongodb")


def validate_db_type(db_type: str, field_name: str = "db_type") -> str:
    """Strict allow-list, not a blacklist — db_type ends up inside a
    server-generated remote filename (see routes.py's `remote_file`), so
    constraining it to exactly the three supported engine names makes it
    impossible for that filename to ever contain a shell metacharacter,
    regardless of what quoting is or isn't applied downstream."""
    if db_type not in _ALLOWED_DB_TYPES:
        raise SSHError(f"{field_name} must be one of: {', '.join(_ALLOWED_DB_TYPES)}.")
    return db_type


def validate_remote_path(path: str, field_name: str = "path") -> str:
    """
    Shape validation for a path on the REMOTE (customer) server — there is
    no local trusted root to contain this within (unlike path_safety.py's
    LOG_STORE_PATH-relative checks), since the whole point is addressing
    wherever the DB's own log file happens to live on a filesystem this
    tool doesn't control. This deliberately does not attempt to blacklist
    shell metacharacters (a legitimate path can, in principle, contain
    almost any printable character) — it only rejects the things that are
    never legitimate in a path at all (empty, control/newline characters,
    absurd length, not absolute). Every embedding of the returned value
    into a shell command must still go through shlex.quote().
    """
    if path is None or not path.strip():
        raise SSHError(f"{field_name} is required.")
    path = path.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path):
        raise SSHError(f"{field_name} contains control characters.")
    if not path.startswith("/"):
        raise SSHError(f"{field_name} must be an absolute path.")
    if len(path) > 4096:
        raise SSHError(f"{field_name} is too long.")
    return path


def validate_ssh_target(host: str, port) -> tuple[str, int]:
    """
    Shape/format validation only for the SSH host/port — NOT an SSRF
    control. This tool legitimately needs to reach RFC1918/private
    database servers, so no address range is blocked here; per-request SSH
    credentials mean any logged-in user can already direct this module at
    any host they type in, which is a standing, broader risk than shape
    validation can close (see Remaining risks in the Security Change Set
    05 report) — tracked, not solved, by this function.
    """
    if not host or not host.strip():
        raise SSHError("SSH host is required.")
    host = host.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in host) or " " in host:
        raise SSHError("SSH host contains invalid characters.")
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        raise SSHError("SSH port must be a number.")
    if not (1 <= port_int <= 65535):
        raise SSHError("SSH port must be between 1 and 65535.")
    return host, port_int


_VALID_HOST_KEY_POLICIES = ("strict", "auto_add")


def _apply_host_key_policy(client: paramiko.SSHClient, host_key_policy: str,
                           known_hosts_path: str | None) -> None:
    """
    Configure `client`'s SSH host-identity verification (Security Change
    Set 06). Fails closed: an unrecognized policy value raises SSHError
    rather than silently falling back to AutoAddPolicy.

    "strict": load known_hosts (system, plus an optional app-specific
    file) and reject any host not already known. A host whose presented
    key doesn't MATCH what's on record is always rejected by paramiko
    itself regardless of policy — that check isn't something either
    policy value can disable, so it isn't handled specially here.

    "auto_add": trust-on-first-use, preserved only for explicit backward
    compatibility — logs a warning every time it's used so the insecure
    mode is never silently in effect.
    """
    if host_key_policy not in _VALID_HOST_KEY_POLICIES:
        raise SSHError(
            f"Invalid SSH host-key policy '{host_key_policy}' — must be one "
            f"of: {', '.join(_VALID_HOST_KEY_POLICIES)}."
        )

    if host_key_policy == "auto_add":
        logger.warning(
            "SSH_HOST_KEY_POLICY=auto_add — SSH host keys are being trusted "
            "on first connection with NO verification (insecure trust-on-"
            "first-use). Set SSH_HOST_KEY_POLICY=strict for production use."
        )
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        return

    # strict: a missing *system* known_hosts file is normal (this tool
    # commonly runs in a container with none) and paramiko itself silently
    # tolerates that; a configured, explicit known_hosts path is a
    # deliberate server-side setting, so a problem loading THAT one fails
    # closed instead of being swallowed.
    client.load_system_host_keys()
    if known_hosts_path:
        try:
            client.load_host_keys(known_hosts_path)
        except Exception as exc:
            logger.error("Could not load configured SSH known_hosts file: %s", exc)
            raise SSHError(
                "Server-side SSH known_hosts configuration could not be loaded."
            ) from exc
    client.set_missing_host_key_policy(paramiko.RejectPolicy())


def get_client(host: str, port: int, username: str, password: str,
               connect_timeout: int = 10, host_key_policy: str = "strict",
               known_hosts_path: str | None = None) -> paramiko.SSHClient:
    """
    Open and return an SSH client. Caller is responsible for calling
    client.close() in a finally block.

    host_key_policy/known_hosts_path control SSH host-identity
    verification (Security Change Set 06) — see _apply_host_key_policy().
    Defaults to "strict" here so this function can never be called
    without host-key verification by accident; routes.py's callers pass
    in the Flask-config-resolved value (current_app.config["SSH_HOST_KEY_
    POLICY"]) explicitly, keeping this function itself free of any Flask/
    current_app dependency and independently testable — the same
    resolve-in-the-route-then-pass-in-explicitly pattern this codebase
    already uses for REMOTE_CONNECT_TIMEOUT_SECONDS.
    """
    client = paramiko.SSHClient()
    _apply_host_key_policy(client, host_key_policy, known_hosts_path)
    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=connect_timeout,
            look_for_keys=False,
            allow_agent=False,
        )
        logger.debug("SSH connected to %s:%s as %s", host, port, username)
        return client
    except Exception as exc:
        raise SSHError(f"Cannot connect to {host}:{port} — {exc}") from exc


def exec_command(client: paramiko.SSHClient, command: str,
                 timeout: int = 300) -> tuple[int, str, str]:
    """
    Execute a command and return (exit_code, stdout, stderr).
    timeout covers the full execution time (important for large grep jobs).
    """
    try:
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        return exit_code, out.strip(), err.strip()
    except Exception as exc:
        raise SSHError(f"Command execution failed: {exc}") from exc


def get_file_info(client: paramiko.SSHClient, filepath: str) -> dict | None:
    """
    Return file metadata dict or None if file does not exist.
    Uses stat(1) which is available on all Linux systems.
    """
    filepath = validate_remote_path(filepath, "filepath")
    exit_code, out, _ = exec_command(
        client,
        f"stat -c \"%s %Y %n\" {shlex.quote(filepath)} 2>/dev/null",
        timeout=10,
    )
    if exit_code != 0 or not out.strip():
        return None
    parts = out.strip().split(None, 2)
    if len(parts) < 2:
        return None
    size_bytes = int(parts[0])
    return {
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / 1024 / 1024, 2),
        "size_gb": round(size_bytes / 1024 / 1024 / 1024, 3),
    }


def get_disk_free_gb(client: paramiko.SSHClient, path: str) -> float | None:
    """Return free GB on the filesystem containing `path`."""
    path = validate_remote_path(path, "path")
    exit_code, out, _ = exec_command(
        client,
        f"df -B1 {shlex.quote(path)} 2>/dev/null | tail -1",
        timeout=10,
    )
    if exit_code != 0 or not out.strip():
        return None
    parts = out.split()
    if len(parts) < 4:
        return None
    try:
        return round(int(parts[3]) / 1024 / 1024 / 1024, 2)
    except (ValueError, IndexError):
        return None


def get_local_disk_free_gb(path: str) -> float:
    """Free GB on the Docker container filesystem at path."""
    stat_result = os.statvfs(path)
    return round(stat_result.f_bavail * stat_result.f_frsize / 1024 / 1024 / 1024, 2)


def sftp_get(client: paramiko.SSHClient, remote_path: str,
             local_path: str) -> None:
    """Copy a single file from remote server to local path via SFTP."""
    sftp = None
    try:
        sftp = client.open_sftp()
        sftp.get(remote_path, local_path)
        logger.debug("SFTP copied %s -> %s", remote_path, local_path)
    except Exception as exc:
        raise SSHError(f"SFTP copy failed: {exc}") from exc
    finally:
        if sftp:
            sftp.close()


def delete_remote_file(client: paramiko.SSHClient, filepath: str) -> None:
    """Delete a file on the remote server. Logs warning on command failure
    but does not raise for that case; an invalid `filepath` shape still
    raises SSHError (defense in depth — every caller in this module only
    ever passes a server-generated path here, so this should never
    actually trigger in practice)."""
    filepath = validate_remote_path(filepath, "filepath")
    exit_code, _, err = exec_command(
        client, f"rm -f {shlex.quote(filepath)}", timeout=10
    )
    if exit_code != 0:
        logger.warning("Could not delete remote file %s: %s", filepath, err)
