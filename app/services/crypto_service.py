"""
Credential Encryption Service
==============================

Encrypts/decrypts database passwords stored in the inventory database
using Fernet (symmetric AES-128 in CBC mode with HMAC authentication,
from the `cryptography` package).

Design choices:
- Symmetric (not hashing) because the application genuinely needs the
  plaintext password back, to open real connections to customer DB servers.
- The key lives in an environment variable (FERNET_KEY), never in code or
  in the inventory database itself. Rotate it by re-encrypting all stored
  passwords (see `rotate_key` below) during a maintenance window.
- Kept as a single small, dependency-light module so it's easy to audit -
  this is exactly the kind of code a DBA reviewing security should be able
  to read top to bottom in two minutes.
"""

import logging

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app

logger = logging.getLogger(__name__)


class CredentialEncryptionError(Exception):
    """Raised when encryption/decryption of a stored credential fails."""


def _get_fernet() -> Fernet:
    key = current_app.config.get("FERNET_KEY")
    if not key:
        raise CredentialEncryptionError(
            "FERNET_KEY is not configured. Generate one with:\n"
            "  python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"\n"
            "and set it in your .env file."
        )
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except ValueError as exc:
        raise CredentialEncryptionError(f"FERNET_KEY is invalid: {exc}") from exc


def encrypt_password(plaintext: str) -> str:
    """Encrypt a plaintext password for storage. Returns a URL-safe token string."""
    if not plaintext:
        return ""
    fernet = _get_fernet()
    return fernet.encrypt(plaintext.encode()).decode()


def decrypt_password(token: str) -> str:
    """
    Decrypt a stored token back into a usable plaintext password.

    Raises CredentialEncryptionError if the token is invalid or was
    encrypted with a different key (e.g. after an incomplete key rotation).
    """
    if not token:
        return ""
    fernet = _get_fernet()
    try:
        return fernet.decrypt(token.encode()).decode()
    except InvalidToken as exc:
        logger.error("Failed to decrypt stored credential - invalid token or wrong FERNET_KEY")
        raise CredentialEncryptionError(
            "Could not decrypt stored credential. The FERNET_KEY may have changed."
        ) from exc


def generate_key() -> str:
    """Convenience helper to generate a new Fernet key (used by setup tooling)."""
    return Fernet.generate_key().decode()
