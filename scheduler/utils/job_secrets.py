"""Masking of secrets held inline in a job definition, shared by both editions.

Every place that returns a job to a reader (job reads and lists, version history) goes through
:func:`mask_job_secrets`. The edit form loads that masked copy and sends it back, so every update goes through
:func:`restore_masked_secrets`, which keeps the stored value wherever the update still carries the mask and the
secret still goes to the same address.
Imports nothing outside the standard library.
"""

from __future__ import annotations

import copy
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

MASKED_SECRET = "********"

# HTTP header names whose values are credentials. Matched case-insensitively; any name containing one of the
# SENSITIVE_HEADER_PARTS counts too (X-Api-Key, X-Auth-Token, Private-Token, ...).
SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
SENSITIVE_HEADER_PARTS = ("token", "secret", "password", "api-key", "apikey", "auth")

_URI_EXECUTORS = ("sql", "sensor")
_HEADER_EXECUTORS = ("http", "sensor")


def is_sensitive_header(name: Any) -> bool:
    lowered = str(name or "").strip().lower()
    return lowered in SENSITIVE_HEADERS or any(part in lowered for part in SENSITIVE_HEADER_PARTS)


def _mask_url_password(url: Any) -> Any:
    """Replace the password in ``scheme://user:password@host/...`` (a git source URL) with the mask."""
    if not isinstance(url, str) or "@" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.password:
        return url
    netloc = parts.netloc.rsplit("@", 1)[1]
    userinfo = f"{parts.username}:{MASKED_SECRET}" if parts.username else MASKED_SECRET
    return urlunsplit((parts.scheme, f"{userinfo}@{netloc}", parts.path, parts.query, parts.fragment))


def mask_job_secrets(doc: Optional[dict]) -> Optional[dict]:
    """Return a copy of a job document (or version snapshot) with every inline secret replaced by the mask."""
    if not isinstance(doc, dict):
        return doc
    data = copy.deepcopy(doc)
    executor = data.get("executor")
    if isinstance(executor, dict):
        exec_type = executor.get("type")
        if exec_type in _URI_EXECUTORS and "connection_uri" in executor:
            executor["connection_uri"] = MASKED_SECRET if executor["connection_uri"] else None
        if exec_type in _HEADER_EXECUTORS and isinstance(executor.get("headers"), dict):
            executor["headers"] = {
                k: (MASKED_SECRET if v and is_sensitive_header(k) else v) for k, v in executor["headers"].items()
            }
        kerberos = executor.get("kerberos")
        if isinstance(kerberos, dict) and kerberos.get("keytab"):
            kerberos["keytab"] = MASKED_SECRET
    source = data.get("source")
    if isinstance(source, dict) and source.get("url"):
        source["url"] = _mask_url_password(source["url"])
    return data


class MaskedSecretTargetChanged(ValueError):
    """An update keeps a masked secret but sends it somewhere new, so the stored value can't be filled back in.

    ``errors`` names each field to re-enter. Both editions answer it with a 422.
    """

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _origin(url: Any) -> Optional[tuple]:
    """``(scheme, host, port)`` of a URL, with the default port filled in; None when it can't be read."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, (parts.hostname or "").lower(), port)


def _same_destination(new_url: Any, old_url: Any) -> bool:
    new_origin, old_origin = _origin(new_url), _origin(old_url)
    if new_origin is None or old_origin is None:
        return new_url == old_url
    return new_origin == old_origin


def _header_destination(executor: dict) -> Any:
    """Where an executor sends its headers: an HTTP job's ``url``, an HTTP sensor's ``target``."""
    if executor.get("type") == "http":
        return executor.get("url")
    if executor.get("type") == "sensor":
        return (executor.get("sensor_type") or "http", executor.get("target"))
    return None


def restore_masked_secrets(new: dict, old: Optional[dict]) -> dict:
    """Put the stored secret back wherever ``new`` still holds the masked value it was shown.

    ``new`` is the merged document about to be saved and is changed in place (and returned). A secret is only
    restored from ``old`` when it would go to the same place: same executor type and header name, and the same
    scheme, host and port for the URL the header or password is sent to. When an update keeps a masked header or
    git password but points it somewhere else, the stored value is not filled in and
    :class:`MaskedSecretTargetChanged` asks the caller to re-enter it, so editing an address can never carry a
    stored credential to a new server.
    """
    if not isinstance(new, dict) or not isinstance(old, dict):
        return new
    errors: list[str] = []
    new_exec = new.get("executor")
    old_exec = old.get("executor")
    if isinstance(new_exec, dict) and isinstance(old_exec, dict) and new_exec.get("type") == old_exec.get("type"):
        if new_exec.get("connection_uri") == MASKED_SECRET:
            new_exec["connection_uri"] = old_exec.get("connection_uri")
        new_headers, old_headers = new_exec.get("headers"), old_exec.get("headers")
        if isinstance(new_headers, dict) and isinstance(old_headers, dict):
            new_dest, old_dest = _header_destination(new_exec), _header_destination(old_exec)
            if isinstance(new_dest, tuple):  # sensor: (sensor_type, target)
                same_place = new_dest[0] == old_dest[0] and _same_destination(new_dest[1], old_dest[1])
            else:
                same_place = _same_destination(new_dest, old_dest)
            for name, value in list(new_headers.items()):
                if value == MASKED_SECRET and name in old_headers:
                    if same_place:
                        new_headers[name] = old_headers[name]
                    else:
                        errors.append(
                            f"executor.headers.{name}: the job now sends to a different address, so enter this "
                            "header's value again (the stored one isn't sent to a new address)"
                        )
        new_krb, old_krb = new_exec.get("kerberos"), old_exec.get("kerberos")
        if isinstance(new_krb, dict) and isinstance(old_krb, dict) and new_krb.get("keytab") == MASKED_SECRET:
            new_krb["keytab"] = old_krb.get("keytab")
    new_src, old_src = new.get("source"), old.get("source")
    if isinstance(new_src, dict) and isinstance(old_src, dict):
        old_url, new_url = old_src.get("url"), new_src.get("url")
        if new_url and new_url != old_url and new_url == _mask_url_password(old_url):
            new_src["url"] = old_url
        elif isinstance(new_url, str) and f":{MASKED_SECRET}@" in new_url and isinstance(old_url, str):
            errors.append(
                "source.url: the repository address changed, so enter its password or token again "
                "(the stored one isn't sent to a new address)"
            )
    if errors:
        raise MaskedSecretTargetChanged(errors)
    return new


def apply_retry_count_update(update: dict, existing: Optional[dict]) -> dict:
    """Map the simplified ``retry_count`` field of an update onto ``max_retries`` (in place; returns ``update``).

    The edit form has always sent both fields. ``retry_count`` wins unless the same update also changes
    ``max_retries`` away from its stored value, which means the caller set that one on purpose.
    """
    retry_count = update.pop("retry_count", None)
    if retry_count is None:
        return update
    stored = int((existing or {}).get("max_retries") or 0)
    if "max_retries" in update and update["max_retries"] is not None and int(update["max_retries"]) != stored:
        return update
    update["max_retries"] = int(retry_count)
    return update
