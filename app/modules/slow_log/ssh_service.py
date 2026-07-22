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
import stat

import paramiko

logger = logging.getLogger(__name__)


class SSHError(Exception):
    """Raised on SSH connection or command failure."""


def get_client(host: str, port: int, username: str, password: str,
               connect_timeout: int = 10) -> paramiko.SSHClient:
    """
    Open and return an SSH client. Caller is responsible for calling
    client.close() in a finally block.
    """
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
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
    exit_code, out, _ = exec_command(
        client,
        f'stat -c "%s %Y %n" "{filepath}" 2>/dev/null',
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
    exit_code, out, _ = exec_command(
        client,
        f'df -B1 "{path}" 2>/dev/null | tail -1',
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
    """Delete a file on the remote server. Logs warning on failure but does not raise."""
    exit_code, _, err = exec_command(
        client, f'rm -f "{filepath}"', timeout=10
    )
    if exit_code != 0:
        logger.warning("Could not delete remote file %s: %s", filepath, err)
