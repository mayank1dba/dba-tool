"""
EmailSettings — persisted, ADMIN-editable outbound-email configuration
(Settings -> Integrations -> Outbound Email).

Single-row table (this is a single-tenant internal tool — one SMTP/SES
configuration for the whole deployment, same "one configuration, not
per-user" shape as PMM's env-var config). The SMTP password is never
stored in plaintext: `smtp_password_encrypted` holds a Fernet token from
app/services/crypto_service.py, the same mechanism already used for
Server/LoadTestServer stored credentials.

On first access (see get_or_create() in app/services/email_service.py)
this table is seeded from the legacy MAIL_*/APP_BASE_URL/*_EXPIRY_MINUTES
environment-backed Flask config values, so a deployment that only ever
set those in .env keeps working unchanged after this feature ships; from
that point on, this table — not app.config — is the source of truth, and
an ADMIN can edit it from the UI without a restart.
"""

from datetime import datetime

from app.extensions import db

PROVIDERS = ("custom", "m365", "ses", "gmail")
SECURITY_MODES = ("starttls", "ssl", "none")


class EmailSettings(db.Model):
    __tablename__ = "email_settings"

    id = db.Column(db.Integer, primary_key=True)

    enabled = db.Column(db.Boolean, nullable=False, default=False)
    provider = db.Column(db.String(20), nullable=False, default="custom")

    smtp_host = db.Column(db.String(255), nullable=False, default="")
    smtp_port = db.Column(db.Integer, nullable=False, default=587)
    security = db.Column(db.String(10), nullable=False, default="starttls")  # starttls | ssl | none
    auth_required = db.Column(db.Boolean, nullable=False, default=True)
    smtp_username = db.Column(db.String(255), nullable=False, default="")
    # Fernet token (see crypto_service.encrypt_password/decrypt_password) —
    # NEVER a plaintext password. Null/empty means "no credential stored."
    smtp_password_encrypted = db.Column(db.Text, nullable=True)

    from_email = db.Column(db.String(255), nullable=False, default="")
    from_name = db.Column(db.String(255), nullable=False, default="DBA Tool")

    app_base_url = db.Column(db.String(500), nullable=False, default="")
    password_reset_expiry_minutes = db.Column(db.Integer, nullable=False, default=60)
    account_setup_expiry_minutes = db.Column(db.Integer, nullable=False, default=1440)

    # Applies only to application-generated account-setup/password-reset
    # email (see email_service.py's rate limiter) — never to admin-initiated
    # test emails. 0 disables the corresponding limit.
    rate_limit_per_minute = db.Column(db.Integer, nullable=False, default=30)
    per_recipient_cooldown_minutes = db.Column(db.Integer, nullable=False, default=15)

    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    @property
    def has_credential(self) -> bool:
        return bool(self.smtp_password_encrypted)

    def __repr__(self) -> str:
        return f"<EmailSettings provider={self.provider} enabled={self.enabled}>"
