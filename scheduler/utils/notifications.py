"""Bounded, operator-approved failure/SLA notification delivery."""

import json
import logging
import os
import queue
import smtplib
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import EmailMessage
from itertools import islice
from urllib.parse import urlsplit

log = logging.getLogger("scheduler.notifications")

WEBHOOK_MAX_ERROR_LEN = 2000
WEBHOOK_MAX_DESTINATIONS = 8
_ORIGINS_ENV = "HYDRA_WEBHOOK_ALLOWED_ORIGINS"
_NOTIFICATION_WORKERS = 4
_pending: queue.Queue = queue.Queue(maxsize=64)
_start_lock = threading.Lock()
_started = False


def _origin(url: str, *, origin_only: bool = False) -> tuple[str, str, int]:
    # Permit configured intranet endpoints too, but never allow them implicitly.
    if not isinstance(url, str) or url != url.strip() or any(ord(ch) < 33 for ch in url) or "\\" in url:
        raise ValueError("malformed URL")
    target = urlsplit(url)
    if (
        target.scheme not in ("http", "https")
        or not target.hostname
        or target.username is not None
        or target.password is not None
    ):
        raise ValueError("invalid webhook origin")
    if target.fragment or origin_only and (target.path not in ("", "/") or target.query):
        raise ValueError("invalid webhook origin")
    if target.port == 0:
        raise ValueError("invalid webhook port")
    return target.scheme, target.hostname, target.port or (443 if target.scheme == "https" else 80)


def _configured_origins() -> set[tuple[str, str, int]]:
    result = set()
    for item in os.getenv(_ORIGINS_ENV, "").split(","):
        if item.strip():
            try:
                result.add(_origin(item.strip(), origin_only=True))
            except ValueError:
                log.warning("Ignoring a malformed %s entry", _ORIGINS_ENV)
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fire_webhooks(webhooks: list, job_id: str, run_id: str, error_message: str):
    """Send only to exact operator-configured origins; never follow redirects."""
    allowed = _configured_origins()
    if not allowed:
        log.warning("Webhook delivery disabled: no origins configured (%s)", _ORIGINS_ENV)
        return
    # No inherited proxy configuration and no response bodies. The operator
    # also needs a restrictive network policy for the configured destinations.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    # Jobs may print credentials to stderr. Only send identifiers and the
    # failure event, never log text or credentials from the exception.
    payload = json.dumps({"job_id": job_id, "run_id": run_id, "event": "job_failure_or_sla", "error_message": ""}).encode()
    for url in islice(webhooks, WEBHOOK_MAX_DESTINATIONS):
        try:
            if _origin(url) not in allowed:
                log.warning("Skipping webhook destination outside configured origins")
                continue
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with opener.open(req, timeout=5):  # portable-ok: HTTP response, not text file
                pass
        except urllib.error.HTTPError as exc:
            exc.close()
            log.warning("Webhook POST failed (HTTP %s)", exc.code)
        except (OSError, ValueError) as exc:
            log.warning("Webhook POST failed (%s)", type(exc).__name__)


def send_smtp_alert(
    host: str, port: int, use_ssl: bool, use_tls: bool, timeout: int,
    username: str, password: str, message: EmailMessage,
) -> bool:
    """Use only exact approved relays with certificate-verifying TLS."""
    if not host or (not use_ssl and not use_tls):
        log.warning("Skipping SMTP notification without a valid TLS relay")
        return False
    scheme = "smtps" if use_ssl else "smtp+starttls"
    # Bracket literal IPv6 in allowlist URIs while keeping socket host raw.
    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    try:
        requested = _relay_origin(f"{scheme}://{host_part}:{port}")
    except ValueError:
        log.warning("Skipping SMTP notification with an invalid relay")
        return False
    allowed = set()
    for setting in os.getenv("HYDRA_SMTP_ALLOWED_RELAYS", "").split(","):
        if setting.strip():
            try:
                allowed.add(_relay_origin(setting.strip()))
            except ValueError:
                log.warning("Ignoring a malformed HYDRA_SMTP_ALLOWED_RELAYS entry")
    if requested not in allowed:
        log.warning("Skipping SMTP relay outside configured origins")
        return False

    context = ssl.create_default_context()
    options = {"host": requested[1], "port": port, "timeout": max(1, min(timeout, 10))}
    try:
        connection = smtplib.SMTP_SSL(context=context, **options) if use_ssl else smtplib.SMTP(**options)
        with connection as client:
            if not use_ssl:
                client.starttls(context=context)
            if username:
                client.login(username, password)
            client.send_message(message)
        return True
    except (OSError, ValueError) as exc:
        log.warning("SMTP notification failed (%s)", type(exc).__name__)
        return False


def _relay_origin(raw: str) -> tuple[str, str, int]:
    if raw != raw.strip() or any(ord(ch) < 33 for ch in raw) or "\\" in raw:
        raise ValueError("invalid relay")
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in {"smtps", "smtp+starttls"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.port == 0
    ):
        raise ValueError("invalid relay")
    return parsed.scheme, parsed.hostname, parsed.port or (465 if parsed.scheme == "smtps" else 587)


def _delivery_loop() -> None:
    while True:
        callback, args = _pending.get()
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Notification delivery failed (%s)", type(exc).__name__)
        finally:
            _pending.task_done()


def submit_notification(callback: Callable, *args) -> bool:
    """Bound concurrent and queued best-effort work; never block the scheduler."""
    global _started
    with _start_lock:
        if not _started:
            for _ in range(_NOTIFICATION_WORKERS):
                threading.Thread(target=_delivery_loop, daemon=True, name="hydra-notification-delivery").start()
            _started = True
    try:
        _pending.put_nowait((callback, args))
        return True
    except queue.Full:
        log.warning("Notification queue full; dropping best-effort delivery")
        return False


def fire_webhooks_async(webhooks: list, job_id: str, run_id: str, error_message: str):
    if webhooks:
        submit_notification(fire_webhooks, webhooks[:WEBHOOK_MAX_DESTINATIONS], job_id, run_id, "")
