"""
Outbound-email rate limiting tests: global per-minute cap, per-recipient
cooldown, and the explicit "test email always bypasses both" requirement.
Calls email_service functions directly against a mocked SMTP client — no
real network.
"""

from app.services import email_service
from tests.test_email_service import _configure_mail, fake_smtp  # noqa: F401


def _send(to="user@example.com"):
    return email_service.send_password_reset_email(
        to=to, username="user", reset_url="https://x/reset-password/tok", expiry_hours=1,
    )


# ── global per-minute cap ───────────────────────────────────────────────

def test_global_rate_limit_blocks_after_cap(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=2, per_recipient_cooldown_minutes=0)
    with app.app_context():
        r1 = _send("a@example.com")
        r2 = _send("b@example.com")
        r3 = _send("c@example.com")
    assert r1.sent is True
    assert r2.sent is True
    assert r3.sent is False
    assert "rate limit" in r3.error.lower()


def test_global_rate_limit_disabled_when_zero(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=0, per_recipient_cooldown_minutes=0)
    with app.app_context():
        results = [_send(f"user{i}@example.com") for i in range(10)]
    assert all(r.sent for r in results)


# ── per-recipient cooldown ───────────────────────────────────────────────

def test_per_recipient_cooldown_blocks_repeat_send(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=0, per_recipient_cooldown_minutes=15)
    with app.app_context():
        r1 = _send("repeat@example.com")
        r2 = _send("repeat@example.com")
    assert r1.sent is True
    assert r2.sent is False
    assert "already" in r2.error.lower()


def test_per_recipient_cooldown_does_not_block_different_recipients(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=0, per_recipient_cooldown_minutes=15)
    with app.app_context():
        r1 = _send("one@example.com")
        r2 = _send("two@example.com")
    assert r1.sent is True
    assert r2.sent is True


def test_per_recipient_cooldown_disabled_when_zero(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=0, per_recipient_cooldown_minutes=0)
    with app.app_context():
        r1 = _send("same@example.com")
        r2 = _send("same@example.com")
    assert r1.sent is True
    assert r2.sent is True


# ── test email bypasses both limits ───────────────────────────────────────

def test_send_test_email_bypasses_global_rate_limit(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=1, per_recipient_cooldown_minutes=0)
    with app.app_context():
        assert _send("first@example.com").sent is True
        assert _send("second@example.com").sent is False  # global cap hit
        # Test email still goes through despite the cap already being hit.
        result = email_service.send_test_email("admin@example.com")
    assert result.sent is True


def test_send_test_email_bypasses_per_recipient_cooldown(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=0, per_recipient_cooldown_minutes=60)
    with app.app_context():
        assert _send("target@example.com").sent is True
        # Same address, application email would now be blocked...
        assert _send("target@example.com").sent is False
        # ...but a test email to the same address is not.
        result = email_service.send_test_email("target@example.com")
    assert result.sent is True


def test_test_connection_bypasses_enabled_gate_and_rate_limit(app, fake_smtp):
    _configure_mail(app, MAIL_ENABLED=False, rate_limit_per_minute=0, per_recipient_cooldown_minutes=0)
    with app.app_context():
        result = email_service.test_connection()
    assert result.ok is True


# ── rate-limited application email never counted against test bypass state ─

def test_blocked_application_send_does_not_consume_rate_limit_twice(app, fake_smtp):
    _configure_mail(app, rate_limit_per_minute=1, per_recipient_cooldown_minutes=0)
    with app.app_context():
        assert _send("only@example.com").sent is True
        blocked = _send("blocked@example.com")
    assert blocked.sent is False
    assert len(fake_smtp.instances) == 1  # the blocked attempt never reached SMTP
