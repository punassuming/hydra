"""Webhook isolation checks use only synthetic destinations and mock I/O."""

from unittest.mock import MagicMock, patch

from scheduler.utils import notifications


def test_no_implicit_origin_or_job_log_redaction(monkeypatch):
    monkeypatch.delenv("HYDRA_WEBHOOK_ALLOWED_ORIGINS", raising=False)
    with patch.object(notifications.urllib.request, "build_opener") as make:
        notifications.fire_webhooks(["https://example.invalid/service"], "job", "run", "private log")
        make.assert_not_called()

    monkeypatch.setenv("HYDRA_WEBHOOK_ALLOWED_ORIGINS", "https://example.invalid")
    opener = MagicMock()
    with patch.object(notifications.urllib.request, "build_opener", return_value=opener) as make:
        notifications.fire_webhooks(
            ["https://example.invalid/service", "https://example.invalid:8443/service", "http://example.invalid/service"],
            "job",
            "run",
            "private log",
        )
        assert isinstance(make.call_args.args[-1], notifications._NoRedirect)
        opener.open.assert_called_once()
        req = opener.open.call_args.args[0]
        assert req.full_url == "https://example.invalid/service"
        assert b"private log" not in req.data


def test_redirects_not_followed():
    assert notifications._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid") is None


def test_notification_overload_rejects_instead_of_blocking(monkeypatch):
    import queue

    pending = queue.Queue(maxsize=1)
    monkeypatch.setattr(notifications, "_pending", pending)
    monkeypatch.setattr(notifications, "_started", True)
    assert notifications.submit_notification(lambda: None)
    assert not notifications.submit_notification(lambda: None)


def test_smtp_requires_operator_relay_and_verifies_tls(monkeypatch):
    from email.message import EmailMessage

    monkeypatch.delenv("HYDRA_SMTP_ALLOWED_RELAYS", raising=False)
    message = EmailMessage()
    with patch.object(notifications.smtplib, "SMTP") as smtp:
        assert not notifications.send_smtp_alert("relay.invalid", 587, False, True, 6, "user", "password", message)
        smtp.assert_not_called()
        monkeypatch.setenv("HYDRA_SMTP_ALLOWED_RELAYS", "smtp+starttls://relay.invalid")
        assert not notifications.send_smtp_alert("relay.invalid", 587, False, False, 6, "user", "password", message)
        assert notifications.send_smtp_alert("relay.invalid", 587, False, True, 10000, "user", "password", message)
        smtp.assert_called_once_with(host="relay.invalid", port=587, timeout=10)
        relay = smtp.return_value.__enter__.return_value
        tls_context = relay.starttls.call_args.kwargs["context"]
        assert tls_context.check_hostname and tls_context.verify_mode == notifications.ssl.CERT_REQUIRED
        relay.login.assert_called_once_with("user", "password")
        relay.send_message.assert_called_once_with(message)
